"""Regression tests for the rc1 audit core fixes (backup/update/scheduler/notifications/DB/bootstrap).

Focus: the High findings and the bootstrap wiring. Domain suites cover the rest.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.bootstrap import build_runtime, critical_predicate, recover
from app.core.config import load_settings
from app.core.exceptions import Busy, DeliveryError, ValidationError
from app.core.permissions import Actor
from app.infrastructure.database.db import Database
from app.infrastructure.database.locks import LockLost, LockManager
from app.infrastructure.storage.local import LocalStorage
from app.main import run
from app.scheduler import ScheduleDef, Scheduler
from app.services.notification_manager.service import fingerprint
from app.services.update_manager.models import InventoryItem
from app.services.update_manager.notifier import UpdateNotifier
from app.services.update_manager.versions import in_track, is_prerelease, key
from tests.backup_helpers import FakeChannel, ScriptedDumper, Sink, make_engine, sql_target
from tests.conftest import FakeClock

TOKEN = "123456789:AAH-test-token-value-0123456789abcdefg"
SYSTEM = Actor.system("test")


def env_for(tmp: Path, **extra: str) -> dict[str, str]:
    base = {"TELEGRAM_BOT_TOKEN": TOKEN, "SUPER_ADMIN_IDS": "1,2", "DATA_DIR": str(tmp / "data"),
            "BACKUP_ROOT": str(tmp / "bk"), "LOG_DIR": str(tmp / "log"),
            "BACKUP_TARGETS_FILE": str(tmp / "targets.json"), "TZ": "Africa/Cairo",
            "ENV_FILE": str(tmp / "none.env"), "INVENTORY_FILE": str(tmp / "inventory.json")}
    base.update(extra)
    return base


def write_targets(tmp: Path) -> None:
    (tmp / "targets.json").write_text(json.dumps({"allowed_roots": [str(tmp)], "targets": [
        {"id": "vw", "type": "sqlite", "path": str(tmp / "vw.sqlite3")}]}))


# ---------------------------------------------------------------- bootstrap / --check

async def test_check_mode_does_not_create_production_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                          capsys: pytest.CaptureFixture[str]) -> None:
    write_targets(tmp_path)
    for k, v in env_for(tmp_path).items():
        monkeypatch.setenv(k, v)
    assert await run(check_only=True) == 0
    assert "check ok" in capsys.readouterr().out
    assert not (tmp_path / "data" / "gnode-ops.db").exists(), "--check must not write to the production database"
    assert not (tmp_path / "bk").exists(), "--check must not create/chmod the backup root"


async def test_check_mode_fails_when_backup_targets_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                            capsys: pytest.CaptureFixture[str]) -> None:
    for k, v in env_for(tmp_path).items():                # no targets file written
        monkeypatch.setenv(k, v)
    assert await run(check_only=True) == 1
    assert "check FAILED" in capsys.readouterr().err


async def test_required_destinations_wired_and_unknown_destination_is_an_error(tmp_path: Path) -> None:
    write_targets(tmp_path)
    mounted = tmp_path / "nas"
    mounted.mkdir()
    rt = await build_runtime(load_settings(env_for(tmp_path, BACKUP_MOUNTED_DIR=str(mounted))))
    try:
        assert rt.services.backups.required == {"mounted"}, "mounted dir is a required destination by default"
        assert rt.errors == []
        assert "backup.redeliver" in {r["id"] for r in await rt.scheduler.list_schedules()}
    finally:
        await rt.close()
    rt = await build_runtime(load_settings(env_for(tmp_path, BACKUP_REQUIRED_DESTINATIONS="telegram")))
    try:
        assert any("required destination" in e for e in rt.errors), "telegram not configured -> vacuous protection must be an error"
    finally:
        await rt.close()


async def test_inventory_loaded_for_critical_even_with_updates_off(tmp_path: Path) -> None:
    write_targets(tmp_path)
    inv = {"services": [{"id": "db", "name": "DB", "image": "acme/db", "critical": True, "containers": ["proj/db"]}]}
    (tmp_path / "inventory.json").write_text(json.dumps(inv))
    rt = await build_runtime(load_settings(env_for(tmp_path)))       # updates OFF by default
    try:
        assert rt.services.updates is None
        is_crit = rt.services.docker.is_critical
        assert is_crit(SimpleNamespace(name="db-1", project="proj", service="db"))
        assert not is_crit(SimpleNamespace(name="db-1", project="other", service="db")), "bare service name must not match across projects"
        assert not is_crit(SimpleNamespace(name="web", project="proj", service="web"))
    finally:
        await rt.close()


async def test_broken_inventory_fails_closed_for_critical(tmp_path: Path) -> None:
    write_targets(tmp_path)
    (tmp_path / "inventory.json").write_text("{not json")
    rt = await build_runtime(load_settings(env_for(tmp_path)))
    try:
        assert rt.errors, "unreadable inventory is a check-failing error"
        assert rt.services.docker.is_critical(SimpleNamespace(name="anything", project="p", service="s"))
    finally:
        await rt.close()


def test_critical_predicate_exact_name_only() -> None:
    item = InventoryItem(id="db", name="DB", image="acme/db", critical=True, containers=("real-db",))
    pred = critical_predicate([item], frozenset())
    assert pred(SimpleNamespace(name="real-db", project="x", service="db"))
    assert not pred(SimpleNamespace(name="other-db", project="x", service="db"))


async def test_recover_takes_instance_lock_and_second_instance_refused(tmp_path: Path) -> None:
    write_targets(tmp_path)
    rt = await build_runtime(load_settings(env_for(tmp_path)))
    rt2 = await build_runtime(load_settings(env_for(tmp_path)))
    try:
        await recover(rt)
        with pytest.raises(Busy):
            await recover(rt2)
    finally:
        await rt.close()
        await rt2.close()


# ---------------------------------------------------------------- backup delivery / retention

async def test_delivery_failure_is_partial_then_redeliver_succeeds(db: Database, tmp_path: Path) -> None:
    sink = Sink()
    channel = FakeChannel(fail=DeliveryError("telegram down"), fail_times=99)
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": ScriptedDumper()},
                      channels=[channel], sink=sink, required=["telegram"])
    res = await eng.run(SYSTEM, "full")
    assert res.status == "partial", "delivery failure must not report success"
    assert ("backup", "backup.failure") not in sink.resolved
    channel.fail = None
    out = await eng.redeliver_failed(SYSTEM)
    assert out["delivered"] >= 1 and out["failed"] == 0


async def test_duplicate_target_ids_produce_one_artifact(db: Database, tmp_path: Path) -> None:
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": ScriptedDumper()})
    res = await eng.run(SYSTEM, "single", ["db1", "db1"])
    assert res.status == "success" and len(res.results) == 1
    rows = await db.fetchall("SELECT id FROM backup_artifacts WHERE status='present'")
    assert len(rows) == 1


async def test_disabled_target_refused_for_single(db: Database, tmp_path: Path) -> None:
    target = sql_target()
    object.__setattr__(target, "enabled", False) if hasattr(target, "enabled") else None
    eng = make_engine(db, tmp_path / "bk", [target], dumpers={"mariadb": ScriptedDumper()})
    if getattr(target, "enabled", True):
        pytest.skip("Target has no enabled flag in this build")
    with pytest.raises(ValidationError):
        await eng.run(SYSTEM, "single", ["db1"])


def test_dangerous_backup_root_refused() -> None:
    for bad in (Path("/"), Path("/etc"), Path("/usr")):
        with pytest.raises(Exception):
            LocalStorage(bad)


def test_verify_backup_script_rejects_garbage_dump(tmp_path: Path) -> None:
    bad = tmp_path / "x.dump"
    bad.write_bytes(b"garbage not pgdump")
    r = subprocess.run([sys.executable, "scripts/verify_backup.py", str(bad)],
                       capture_output=True, text=True, timeout=60, check=False)
    assert r.returncode != 0, r.stdout + r.stderr
    assert os.access("scripts/verify_backup.py", os.X_OK)


# ---------------------------------------------------------------- scheduler / notifications / locks

async def test_scheduler_failed_string_is_failure_not_success(db: Database) -> None:
    sink = Sink()
    sch = Scheduler(db, LockManager(db), ZoneInfo("Africa/Cairo"), sink)  # type: ignore[arg-type]

    async def handler(_: dict[str, Any]) -> str:
        return "failed: disk full"

    sch.register("job.fail", handler)
    await sch.sync([ScheduleDef("s1", "job.fail", {"type": "interval", "minutes": 5})])
    await db.execute("UPDATE schedules SET next_run_at=0 WHERE id='s1'")
    await sch.tick()
    while sch._tasks:
        await asyncio.gather(*list(sch._tasks))
    row = await db.fetchone("SELECT status FROM job_runs ORDER BY id DESC LIMIT 1")
    assert row is not None and row["status"] != "success"
    assert not sink.resolved, "a failed job must not send 'recovered'"


async def test_failed_announcement_does_not_count_as_announced(db: Database) -> None:
    fp = fingerprint("update.available", "web:1.2.3")
    await db.execute(
        "INSERT INTO notifications(fingerprint,category,severity,title,body,status,created_at,due_at) "
        "VALUES (?,?,?,?,?,?,?,?)", (fp, "update.available", "info", "t", "", "failed", 1, 1))
    notifier = UpdateNotifier(db, checker=None, events=Sink())  # type: ignore[arg-type]
    assert await notifier.already_announced("web", "1.2.3") is False
    await db.execute("UPDATE notifications SET status='sent'")
    assert await notifier.already_announced("web", "1.2.3") is True


async def test_lock_heartbeat_aborts_when_lock_stolen(db: Database) -> None:
    locks = LockManager(db)
    with pytest.raises(LockLost):
        async with locks.hold_with_heartbeat("backup", ttl=30, interval=0.05):
            await db.execute("UPDATE locks SET owner='someone-else' WHERE name='backup'")
            await asyncio.sleep(0.3)


async def test_instance_lock_exclusion(db: Database, tmp_path: Path) -> None:
    from app.infrastructure.database.locks import acquire_instance_lock
    first = await acquire_instance_lock(tmp_path)
    try:
        with pytest.raises(Busy):
            await acquire_instance_lock(tmp_path)
    finally:
        await first.release()
    second = await acquire_instance_lock(tmp_path)
    await second.release()


# ---------------------------------------------------------------- versions

def test_version_edges() -> None:
    assert is_prerelease("release-1.2.3-rc1")
    assert key("release-1.2.3-rc1") < key("1.2.3")
    assert key("1.2.3-alpine3.19") < key("1.2.3-alpine3.20")
    assert in_track("v7", "7.1.0")
    assert not in_track("v7", "8.0.0")


def test_fake_clock_fixture_available(clock: FakeClock) -> None:
    assert clock() > 0
