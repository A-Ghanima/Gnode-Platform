from __future__ import annotations

import asyncio
import gzip
import sqlite3
import tarfile
from pathlib import Path

import pytest

from app.core.exceptions import Busy, DeliveryError, DeliveryRejected, DumpFailed, NotFound, PermissionDenied, ValidationError
from app.core.permissions import Actor, Role
from app.infrastructure.database.db import Database
from app.services.backup_manager.dumpers import FilesDumper, SqliteDumper
from app.services.backup_manager.models import Target
from tests.backup_helpers import FakeChannel, ScriptedDumper, Sink, make_engine, make_sqlite, sql_target
from tests.conftest import FakeClock

ADMIN = Actor(10, Role.ADMIN)
OPERATOR = Actor(11, Role.OPERATOR)
READER = Actor(12, Role.READ_ONLY)
SYSTEM = Actor.system()


def files_in(root: Path, tid: str) -> list[str]:
    d = root / tid
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


# ---------------------------------------------------------------- consistency (B-3 regression)
async def test_sqlite_backup_includes_wal_only_writes_while_app_is_running(db: Database, tmp_path: Path) -> None:
    src = tmp_path / "vw" / "db.sqlite3"
    src.parent.mkdir()
    writer = make_sqlite(src, rows=50)                       # app keeps this connection open; rows live only in the -wal file
    assert (tmp_path / "vw" / "db.sqlite3-wal").stat().st_size > 0
    naive = tmp_path / "naive.sqlite3"
    naive.write_bytes(src.read_bytes())                      # what the old backup.sh did: cp of the main file
    n = sqlite3.connect(naive).execute("SELECT COUNT(*) FROM sqlite_master WHERE name='vault'").fetchone()[0]
    assert n == 0, "premise: a live `cp` of a WAL database misses data that only the WAL holds"

    t = Target(id="vw", type="sqlite", kind="database", params={"path": str(src)})
    eng = make_engine(db, tmp_path / "bk", [t])
    res = await eng.run(ADMIN, "single", ["vw"])
    assert res.status == "success"
    writer.execute("INSERT INTO vault(secret) VALUES ('written after backup')")
    writer.commit()
    art = (await eng.list_artifacts("vw"))[0]
    with gzip.open(art["path"], "rb") as f:
        restored = tmp_path / "r.db"
        restored.write_bytes(f.read())
    assert sqlite3.connect(restored).execute("SELECT COUNT(*) FROM vault").fetchone()[0] == 50
    r = await eng.restore_test(ADMIN, art["id"])
    assert r.ok and r.level == "full"
    writer.close()


async def test_sqlite_dumper_refuses_missing_and_corrupt_source(tmp_path: Path) -> None:
    from app.core.exceptions import BackupError
    d = SqliteDumper()
    with pytest.raises(BackupError, match="not found"):
        await d.dump(Target(id="x", type="sqlite", kind="database", params={"path": str(tmp_path / "no.db")}), tmp_path / "o.partial", 5)
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"garbage" * 500)
    with pytest.raises(DumpFailed):
        await d.dump(Target(id="x", type="sqlite", kind="database", params={"path": str(bad)}), tmp_path / "o2.partial", 5)


# ---------------------------------------------------------------- atomicity, isolation, retry
async def test_failed_dump_leaves_no_files_and_no_artifact(db: Database, tmp_path: Path) -> None:
    sink = Sink()
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": ScriptedDumper(exc=DumpFailed("boom"))}, sink=sink)
    res = await eng.run(ADMIN, "full")
    assert res.status == "failed" and "boom" in res.results[0].error
    assert files_in(tmp_path / "bk", "db1") == []
    assert (await db.fetchone("SELECT COUNT(*) AS n FROM backup_artifacts"))["n"] == 0  # type: ignore[index]
    assert sink.emitted[0][:3] == ("backup.failure", "db1", "error")


async def test_one_failing_target_does_not_stop_the_others(db: Database, tmp_path: Path) -> None:
    good = ScriptedDumper()
    eng = make_engine(db, tmp_path / "bk", [sql_target("bad", critical=True), sql_target("good")],
                      dumpers={"mariadb": _Switch({"bad": ScriptedDumper(exc=ValueError("x")), "good": good})})
    sink = Sink()
    eng.events = sink
    res = await eng.run(ADMIN, "full")
    assert res.status == "partial"
    assert {r.target_id: r.status for r in res.results} == {"bad": "failed", "good": "success"}
    assert files_in(tmp_path / "bk", "good")
    assert ("backup.failure", "bad", "critical") == sink.emitted[0][:3]       # critical target -> critical severity
    assert ("backup.failure", "good") in sink.resolved                         # recovery notification for the good one


class _Switch:
    def __init__(self, by_target: dict[str, ScriptedDumper]) -> None:
        self.by = by_target

    async def dump(self, target: Target, out: Path, timeout: float):  # type: ignore[no-untyped-def]
        return await self.by[target.id].dump(target, out, timeout)


async def test_transient_dump_failure_is_retried(db: Database, tmp_path: Path) -> None:
    d = ScriptedDumper(fail_times=1, exc=DumpFailed("connection refused"))
    res = await make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": d}).run(ADMIN, "full")
    assert res.status == "success" and d.calls == 2


async def test_permanent_error_is_not_retried(db: Database, tmp_path: Path) -> None:
    d = ScriptedDumper(exc=ValueError("bad config"))
    res = await make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": d}).run(ADMIN, "full")
    assert res.status == "failed" and d.calls == 1


async def test_artifact_has_manifest_checksum_and_final_name_only(db: Database, tmp_path: Path) -> None:
    import hashlib
    import json
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": ScriptedDumper()})
    await eng.run(ADMIN, "full")
    names = files_in(tmp_path / "bk", "db1")
    assert len(names) == 2 and not any(n.endswith(".partial") for n in names)
    art = (await eng.list_artifacts())[0]
    m = json.loads(Path(art["path"] + ".manifest.json").read_text())
    assert m["sha256"] == hashlib.sha256(Path(art["path"]).read_bytes()).hexdigest() == art["sha256"]
    assert m["size_bytes"] == art["size_bytes"] and m["consistency"] == "scripted" and m["encrypted"] is False


# ---------------------------------------------------------------- delivery never deletes (B-1 regression)
@pytest.mark.parametrize("exc", [DeliveryError("network down"), DeliveryRejected("chat not found"), RuntimeError("weird")])
async def test_failed_upload_keeps_local_backup_and_job_reports_it(db: Database, tmp_path: Path, exc: Exception) -> None:
    ch = FakeChannel(fail=exc)
    sink = Sink()
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": ScriptedDumper()}, channels=[ch], sink=sink)
    res = await eng.run(ADMIN, "full")
    art = (await eng.list_artifacts())[0]
    assert Path(art["path"]).exists() and Path(art["path"] + ".manifest.json").exists(), "OLD BUG: local file was deleted after failed upload"
    assert res.status == "partial" and res.results[0].delivery == {"telegram": "failed"}  # rc2: delivery failure is not success
    d = await db.fetchone("SELECT * FROM backup_deliveries")
    assert d["status"] == "failed" and d["last_error"]  # type: ignore[index]
    assert any(e[0] == "backup.delivery" for e in sink.emitted)


async def test_successful_upload_does_not_delete_local_copy(db: Database, tmp_path: Path) -> None:
    ch = FakeChannel()
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": ScriptedDumper()}, channels=[ch])
    await eng.run(ADMIN, "full")
    assert Path((await eng.list_artifacts())[0]["path"]).exists()
    d = await db.fetchone("SELECT * FROM backup_deliveries")
    assert d["status"] == "delivered" and d["verified"] == 1  # type: ignore[index]


async def test_oversized_file_is_skipped_for_telegram_but_kept_locally(db: Database, tmp_path: Path) -> None:
    ch = FakeChannel(limit=10)
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": ScriptedDumper()}, channels=[ch])
    res = await eng.run(ADMIN, "full")
    assert ch.calls == 0 and res.results[0].delivery == {"telegram": "skipped"}
    assert Path((await eng.list_artifacts())[0]["path"]).exists()


async def test_transient_delivery_error_retried_but_permanent_is_not(db: Database, tmp_path: Path) -> None:
    flaky = FakeChannel(fail=DeliveryError("blip"), fail_times=2)
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": ScriptedDumper()}, channels=[flaky])
    res = await eng.run(ADMIN, "full")
    assert flaky.calls == 3 and res.results[0].delivery == {"telegram": "delivered"}
    rej = FakeChannel(fail=DeliveryRejected("nope"))
    eng2 = make_engine(db, tmp_path / "bk2", [sql_target()], dumpers={"mariadb": ScriptedDumper()}, channels=[rej])
    await eng2.run(ADMIN, "full")
    assert rej.calls == 1


# ---------------------------------------------------------------- locking, idempotency, scheduling
async def test_overlapping_backups_are_refused(db: Database, tmp_path: Path) -> None:
    slow = ScriptedDumper(delay=0.3)
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": slow})
    first = asyncio.create_task(eng.run(ADMIN, "full"))
    for _ in range(100):                      # wait until the lock is actually held, not a fixed sleep
        if await eng.locks.is_locked("backup:global"):
            break
        await asyncio.sleep(0.05)
    with pytest.raises(Busy):
        await eng.run(OPERATOR, "full")
    assert (await first).status == "success"
    assert (await eng.run(ADMIN, "full", force=True)).status == "success"    # lock released afterwards


async def test_scheduled_run_after_restart_does_not_rebackup(db: Database, tmp_path: Path, clock: FakeClock) -> None:
    d = ScriptedDumper()
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": d}, clock=clock)
    assert (await eng.run(SYSTEM, "full", trigger="schedule")).results[0].status == "success"
    clock.advance(600)
    again = await eng.run(SYSTEM, "full", trigger="schedule")
    assert again.results[0].status == "skipped" and d.calls == 1
    clock.advance(3600)
    assert (await eng.run(SYSTEM, "full", trigger="schedule")).results[0].status == "success"
    assert (await eng.run(ADMIN, "full", trigger="manual")).results[0].status == "success"   # manual always runs


async def test_disk_full_is_detected_before_dumping(db: Database, tmp_path: Path) -> None:
    d = ScriptedDumper()
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": d}, min_free_bytes=10**15)
    res = await eng.run(ADMIN, "full")
    assert res.status == "failed" and "MiB free" in res.results[0].error and d.calls == 0


async def test_cancellation_cleans_up_and_releases_lock(db: Database, tmp_path: Path) -> None:
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": ScriptedDumper(delay=5)})
    task = asyncio.create_task(eng.run(ADMIN, "full"))
    for _ in range(100):
        if await db.fetchone("SELECT id FROM backup_jobs WHERE status='running'"):
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert files_in(tmp_path / "bk", "db1") == []
    assert (await db.fetchone("SELECT status FROM backup_jobs"))["status"] == "cancelled"  # type: ignore[index]
    assert not await eng.locks.is_locked("backup:global")


async def test_recover_marks_interrupted_and_removes_partials(db: Database, tmp_path: Path) -> None:
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": ScriptedDumper()})
    jid = await db.execute("INSERT INTO backup_jobs(kind,trigger,status,started_at) VALUES ('full','schedule','running',1)")
    d = tmp_path / "bk" / "db1"
    d.mkdir(parents=True)
    (d / "db1-x.sql.gz.partial").write_bytes(b"half")
    out = await eng.recover()
    assert out["interrupted"] == 1 and out["partials"] >= 1 and not list(d.glob("*.partial"))
    assert (await db.fetchone("SELECT status FROM backup_jobs WHERE id=?", (jid,)))["status"] == "interrupted"  # type: ignore[index]


# ---------------------------------------------------------------- verification, corruption, restore plan
async def _one_artifact(db: Database, tmp_path: Path, tid: str = "db1"):  # type: ignore[no-untyped-def]
    sink = Sink()
    eng = make_engine(db, tmp_path / "bk", [sql_target(tid)], dumpers={"mariadb": ScriptedDumper()}, sink=sink)
    await eng.run(ADMIN, "full")
    return eng, (await eng.list_artifacts())[0], sink


async def test_verify_ok(db: Database, tmp_path: Path) -> None:
    eng, art, _ = await _one_artifact(db, tmp_path)
    ok, detail = await eng.verify_artifact(OPERATOR, art["id"])
    assert ok and "sha256 ok" in detail


async def test_corrupted_backup_is_detected_and_flagged(db: Database, tmp_path: Path) -> None:
    eng, art, sink = await _one_artifact(db, tmp_path)
    p = Path(art["path"])
    raw = bytearray(p.read_bytes())
    raw[len(raw) // 2] ^= 0xFF
    p.write_bytes(bytes(raw))
    ok, detail = await eng.verify_artifact(ADMIN, art["id"])
    assert not ok and "checksum mismatch" in detail
    row = await db.fetchone("SELECT status, verify_status FROM backup_artifacts WHERE id=?", (art["id"],))
    assert (row["status"], row["verify_status"]) == ("corrupt", "failed")  # type: ignore[index]
    assert any(e[0] == "backup.verification" and e[2] == "critical" for e in sink.emitted)
    plan = await eng.restore_plan(ADMIN, art["id"])
    assert not plan.integrity_ok and "INTEGRITY CHECK FAILED" in plan.warnings[0]


async def test_truncated_sql_dump_with_matching_checksum_is_still_rejected(db: Database, tmp_path: Path) -> None:
    from app.services.backup_manager import verify
    p = tmp_path / "t.sql.gz"
    with gzip.open(p, "wb") as f:
        f.write(b"-- MariaDB dump\nCREATE TABLE t (id int);\nINSERT INTO t VALUES (1);\n")   # no trailer = cut off
    with pytest.raises(Exception, match="truncated"):
        await verify.verify_file(p, "mariadb", verify.sha256_file(p))


async def test_missing_file_marked_missing(db: Database, tmp_path: Path) -> None:
    eng, art, _ = await _one_artifact(db, tmp_path)
    Path(art["path"]).unlink()
    ok, detail = await eng.verify_artifact(ADMIN, art["id"])
    assert not ok and "missing" in detail
    assert (await db.fetchone("SELECT status FROM backup_artifacts"))["status"] == "missing"  # type: ignore[index]


async def test_restore_plan_contains_integrity_and_manual_steps(db: Database, tmp_path: Path) -> None:
    eng, art, _ = await _one_artifact(db, tmp_path)
    plan = await eng.restore_plan(OPERATOR, art["id"])
    text = "\n".join(plan.steps)
    assert plan.integrity_ok and art["sha256"] in text and "_restore" in text      # restores into a NEW database
    assert any("never restores into production" in w for w in plan.warnings)
    with pytest.raises(NotFound):
        await eng.restore_plan(OPERATOR, 9999)


async def test_files_backup_restore_test_and_unsafe_archive_rejected(db: Database, tmp_path: Path) -> None:
    src = tmp_path / "app"
    (src / "conf").mkdir(parents=True)
    (src / "conf" / "a.php").write_text("<?php // config")
    (src / "cache").mkdir()
    (src / "cache" / "junk.tmp").write_text("x")
    t = Target(id="cfg", type="files", kind="config", params={"paths": [str(src)], "excludes": ["*.tmp", "cache"]})
    eng = make_engine(db, tmp_path / "bk", [t])
    assert (await eng.run(ADMIN, "single", ["cfg"])).status == "success"
    art = (await eng.list_artifacts("cfg"))[0]
    with tarfile.open(art["path"]) as tf:
        names = tf.getnames()
    assert any(n.endswith("conf/a.php") for n in names) and not any("junk" in n for n in names)
    assert not any(n.startswith("/") for n in names)
    assert (await eng.restore_test(ADMIN, art["id"])).ok
    evil = tmp_path / "evil.tar.gz"
    with tarfile.open(evil, "w:gz") as tf:
        info = tarfile.TarInfo("../../escape.txt")
        info.size = 1
        import io
        tf.addfile(info, io.BytesIO(b"x"))
    from app.services.backup_manager import verify
    with pytest.raises(Exception, match="unsafe path"):
        await verify.verify_file(evil, "files")
    with pytest.raises(Exception):
        verify.restore_into(evil, "files", tmp_path / "dest")
    assert not (tmp_path / "escape.txt").exists()


async def test_files_dumper_empty_and_missing_paths(tmp_path: Path) -> None:
    from app.core.exceptions import BackupError
    d = FilesDumper()
    with pytest.raises(BackupError, match="not found"):
        await d.dump(Target(id="f", type="files", kind="config", params={"paths": [str(tmp_path / "no")], "excludes": []}), tmp_path / "o", 5)
    e = tmp_path / "e"
    e.mkdir()
    (e / "x.tmp").write_text("1")
    with pytest.raises(DumpFailed, match="empty"):
        await d.dump(Target(id="f", type="files", kind="config", params={"paths": [str(e)], "excludes": ["*.tmp"]}), tmp_path / "o2", 5)


# ---------------------------------------------------------------- retention
async def _history(db: Database, tmp_path: Path, clock: FakeClock, n: int, **kw):  # type: ignore[no-untyped-def]
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": ScriptedDumper()}, clock=clock, **kw)
    for _ in range(n):
        await eng.run(ADMIN, "full", force=True)
        clock.advance(86400 * 3)                       # one backup every 3 days
    return eng


async def test_retention_deletes_only_old_surplus_and_keeps_last_n(db: Database, tmp_path: Path, clock: FakeClock) -> None:
    eng = await _history(db, tmp_path, clock, 6, keep_last=2, keep_days=7)     # ages at retention time: 18,15,12,9,6,3 days (clock advances after the last run)
    dec = await eng.apply_retention(ADMIN, dry_run=True)
    assert len(files_in(tmp_path / "bk", "db1")) == 12, "dry-run must not delete"
    assert [d["action"] for d in dec].count("delete") == 4                       # 18, 15, 12, 9 days old; 6 and 3 are the newest two
    await eng.apply_retention(ADMIN)
    alive = await db.fetchall("SELECT id FROM backup_artifacts WHERE status='present' ORDER BY id")
    assert len(alive) == 2 and len(files_in(tmp_path / "bk", "db1")) == 4        # files AND manifests removed together
    assert (await db.fetchone("SELECT delete_reason FROM backup_artifacts WHERE status='deleted'"))["delete_reason"] == "retention"  # type: ignore[index]


async def test_retention_never_deletes_newest_even_if_all_are_old(db: Database, tmp_path: Path, clock: FakeClock) -> None:
    eng = await _history(db, tmp_path, clock, 2, keep_last=2, keep_days=1)
    clock.advance(86400 * 365)
    assert not [d for d in await eng.apply_retention(ADMIN) if d["action"] == "delete"]
    assert len(files_in(tmp_path / "bk", "db1")) == 4


async def test_retention_respects_pins_and_unconfirmed_required_destination(db: Database, tmp_path: Path, clock: FakeClock) -> None:
    ch = FakeChannel(fail=DeliveryError("down"))
    eng = await _history(db, tmp_path, clock, 5, keep_last=1, keep_days=1, channels=[ch], required=["telegram"])
    first = (await db.fetchone("SELECT id FROM backup_artifacts ORDER BY id"))["id"]  # type: ignore[index]
    dec = await eng.apply_retention(ADMIN)
    assert not [d for d in dec if d["action"] == "delete"], "nothing confirmed at the required destination -> nothing deleted"
    assert all("required destination" in d["reason"] for d in dec if d["action"] == "keep")
    ch.fail = None
    await eng.pin(first)
    await db.execute("UPDATE backup_deliveries SET status='delivered', verified=1")
    await eng.apply_retention(ADMIN)
    alive = {r["id"] for r in await db.fetchall("SELECT id FROM backup_artifacts WHERE status='present'")}
    assert first in alive


async def test_retention_keeps_newest_verified_when_newest_are_corrupt(db: Database, tmp_path: Path, clock: FakeClock) -> None:
    eng = await _history(db, tmp_path, clock, 5, keep_last=1, keep_days=1)
    rows = await db.fetchall("SELECT id, path FROM backup_artifacts ORDER BY id")
    Path(rows[-1]["path"]).write_bytes(b"corrupt")
    await eng.verify_artifact(ADMIN, rows[-1]["id"])
    await eng.apply_retention(ADMIN)
    alive = {r["id"] for r in await db.fetchall("SELECT id FROM backup_artifacts WHERE status='present'")}
    assert rows[-2]["id"] in alive, "the newest VERIFIED backup must survive even though a newer (corrupt) one exists"


# ---------------------------------------------------------------- authorization
async def test_permissions_are_enforced_in_the_engine(db: Database, tmp_path: Path) -> None:
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": ScriptedDumper()})
    with pytest.raises(PermissionDenied):
        await eng.run(READER, "full")
    with pytest.raises(PermissionDenied):
        await eng.apply_retention(OPERATOR)
    with pytest.raises(PermissionDenied):
        await eng.restore_plan(READER, 1)
    assert (await eng.run(OPERATOR, "full")).status == "success"
    with pytest.raises(ValidationError):
        await eng.run(ADMIN, "single", [])
    with pytest.raises(NotFound):
        await eng.run(ADMIN, "single", ["nope"])


async def test_job_is_recorded_in_operation_history_and_audit(db: Database, tmp_path: Path) -> None:
    eng = make_engine(db, tmp_path / "bk", [sql_target()], dumpers={"mariadb": ScriptedDumper()})
    res = await eng.run(OPERATOR, "full")
    op = await db.fetchone("SELECT * FROM operations WHERE id=?", (res.operation_id,))
    assert op["kind"] == "backup" and op["status"] == "success" and op["requested_by"] == 11 and op["role"] == "operator"  # type: ignore[index]
    ev = await db.fetchone("SELECT * FROM audit_events WHERE event_type='backup.run'")
    assert ev["user_id"] == 11 and ev["result"] == "ok" and ev["operation_id"] == res.operation_id and ev["duration_ms"] is not None  # type: ignore[index]
