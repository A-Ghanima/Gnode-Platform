"""Start-up wiring: config -> services -> schedules -> recovery. The network is blocked for every test here."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from app.bootstrap import build_runtime, recover, schedule_defs
from app.core.config import load_settings
from app.core.exceptions import ConfigError
from app.main import run
from app.scheduler import validate_spec

TOKEN = "123456789:AAH-test-token-value-0123456789abcdefg"


def env_for(tmp: Path, **extra: str) -> dict[str, str]:
    base = {"TELEGRAM_BOT_TOKEN": TOKEN, "SUPER_ADMIN_IDS": "1,2", "DATA_DIR": str(tmp / "data"), "BACKUP_ROOT": str(tmp / "bk"),
            "LOG_DIR": str(tmp / "log"), "BACKUP_TARGETS_FILE": str(tmp / "targets.json"), "TZ": "Africa/Cairo", "ENV_FILE": str(tmp / "none.env")}
    base.update(extra)
    return base


def write_targets(tmp: Path) -> None:
    (tmp / "targets.json").write_text(json.dumps({"allowed_roots": [str(tmp)], "targets": [
        {"id": "vw", "type": "sqlite", "path": str(tmp / "vw.sqlite3")}]}))


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    async def blocked(*a: Any, **k: Any) -> Any:
        raise AssertionError("network access attempted during a start-up test")

    monkeypatch.setattr(aiohttp.ClientSession, "_request", blocked)


async def test_build_runtime_registers_every_scheduled_job(tmp_path: Path) -> None:
    write_targets(tmp_path)
    rt = await build_runtime(load_settings(env_for(tmp_path)))
    try:
        defs = schedule_defs(rt.services.settings, updates=False)
        for d in defs:
            validate_spec(d.spec)
        assert {d.job_type for d in defs} <= set(rt.scheduler._handlers)
        rows = {r["id"]: r for r in await rt.scheduler.list_schedules()}
        assert {"backup.daily", "backup.retention", "backup.verify", "monitor.sample", "housekeeping"} <= set(rows)
        assert rt.warnings == [] and rt.services.updates is None and rt.services.checker is None
        assert set(rt.services.backups.targets) == {"vw"}
        assert (tmp_path / "bk").stat().st_mode & 0o777 == 0o700
        for uid in (1, 2):
            assert (await rt.services.users.get(uid))["role"] == "super_admin"  # type: ignore[index]
    finally:
        await rt.close()


async def test_missing_targets_file_is_a_warning_not_a_crash(tmp_path: Path) -> None:
    rt = await build_runtime(load_settings(env_for(tmp_path)))
    try:
        assert any("backup targets file not found" in w for w in rt.warnings)
        assert rt.services.backups.targets == {}
    finally:
        await rt.close()


async def test_updates_enabled_with_valid_inventory_wires_checker_and_engine(tmp_path: Path) -> None:
    write_targets(tmp_path)
    inv = {"services": [{"id": "web", "name": "Web", "image": "acme/web", "github": "acme/web", "containers": ["web"]}]}
    (tmp_path / "inventory.json").write_text(json.dumps(inv))
    env = env_for(tmp_path, UPDATES_ENABLED="true", GNODE_ROOT=str(tmp_path), INVENTORY_FILE=str(tmp_path / "inventory.json"))
    rt = await build_runtime(load_settings(env))
    try:
        assert rt.services.updates is not None and rt.services.checker is not None
        assert rt.services.updates.settings.dry_run is True, "dry-run must be the default"
        assert {"updates.scan", "updates.pins"} <= {r["id"] for r in await rt.scheduler.list_schedules()}
    finally:
        await rt.close()


async def test_updates_enabled_with_broken_inventory_degrades_to_disabled(tmp_path: Path) -> None:
    write_targets(tmp_path)
    (tmp_path / "inventory.json").write_text("{not json")
    env = env_for(tmp_path, UPDATES_ENABLED="true", GNODE_ROOT=str(tmp_path), INVENTORY_FILE=str(tmp_path / "inventory.json"))
    rt = await build_runtime(load_settings(env))
    try:
        assert rt.services.updates is None and any("updates disabled" in w for w in rt.warnings)
    finally:
        await rt.close()


async def test_recover_marks_orphaned_work_interrupted_and_never_reruns_it(tmp_path: Path) -> None:
    write_targets(tmp_path)
    rt = await build_runtime(load_settings(env_for(tmp_path)))
    try:
        db = rt.services.db
        await db.execute("INSERT INTO operations(id,kind,target,status,started_at) VALUES (5,'backup','vw','running',1)")
        await db.execute("INSERT INTO backup_jobs(id,operation_id,kind,trigger,status,started_at) VALUES (9,5,'full','manual','running',1)")
        await db.execute("INSERT INTO locks(name,owner,acquired_at,expires_at) VALUES ('backup','dead',1,2)")
        out = await recover(rt)
        assert out["backup"]["interrupted"] == 1 and out["backup"]["locks"] == 1
        assert (await db.fetchone("SELECT status FROM backup_jobs WHERE id=9"))["status"] == "interrupted"  # type: ignore[index]
        assert (await db.fetchone("SELECT status FROM operations WHERE id=5"))["status"] == "interrupted"    # type: ignore[index]
        assert await db.fetchone("SELECT 1 AS x FROM locks WHERE name='backup'") is None
        assert await db.fetchone("SELECT 1 AS x FROM backup_artifacts") is None, "recovery must not start a backup"
    finally:
        await rt.close()


async def test_check_mode_validates_without_polling_or_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    write_targets(tmp_path)
    for k in list(os.environ):
        if k in ("TELEGRAM_BOT_TOKEN", "SUPER_ADMIN_IDS"):
            monkeypatch.delenv(k)
    for k, v in env_for(tmp_path).items():
        monkeypatch.setenv(k, v)
    assert await run(check_only=True) == 0
    assert "check ok" in capsys.readouterr().out
    assert not (tmp_path / "data" / "gnode-ops.db").exists(), "--check must not create/migrate the production DB (rc2)"


async def test_bad_config_exits_2_and_never_prints_the_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    for k, v in env_for(tmp_path, SUPER_ADMIN_IDS="@someone", DATA_DIR="relative").items():
        monkeypatch.setenv(k, v)
    assert await run(check_only=True) == 2
    err = capsys.readouterr().err
    assert "SUPER_ADMIN_IDS" in err and TOKEN not in err
    with pytest.raises(ConfigError):
        load_settings({})


def test_cli_check_runs_as_a_real_process(tmp_path: Path) -> None:
    write_targets(tmp_path)
    env = {**env_for(tmp_path), "PATH": os.environ["PATH"], "PYTHONPATH": str(Path.cwd())}
    r = subprocess.run([sys.executable, "-m", "app.main", "--check"], env=env, capture_output=True, text=True, timeout=60, cwd=tmp_path, check=False)
    assert r.returncode == 0, r.stderr
    assert "check ok" in r.stdout and TOKEN not in r.stdout + r.stderr
    log = (tmp_path / "log" / "gnode-ops.log").read_text()
    assert TOKEN not in log and "startup.config" in log
