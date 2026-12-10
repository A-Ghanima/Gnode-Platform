"""Shipped example files must stay valid: a broken example is the first thing a new deployment copies."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.config import load_dotenv, load_settings
from app.core.exceptions import ConfigError
from app.services.backup_manager.models import load_targets
from app.services.update_manager.inventory import load_inventory

TOKEN = "123456789:AAH-test-token-value-0123456789abcdefg"


def test_backup_targets_example_parses_and_keeps_secrets_out_of_the_file() -> None:
    env = {"NEXTCLOUD_DB_USER": "nc", "NEXTCLOUD_DB_NAME": "nextcloud", "NEXTCLOUD_DB_PASSWORD": "x"}
    targets = {t.id: t for t in load_targets(Path(__file__).resolve().parent.parent / "config" / "backup_targets.example.json", env)}
    assert set(targets) == {"nextcloud-db", "vaultwarden", "npm-config"}
    assert targets["nextcloud-db"].critical and targets["vaultwarden"].type == "sqlite"
    raw = json.loads((Path(__file__).resolve().parent.parent / "config" / "backup_targets.example.json").read_text())
    assert all("password" not in t and "token" not in t for t in raw["targets"])        # only *_env references, never values
    assert all(t["password_env"].isupper() for t in raw["targets"] if "password_env" in t)


def test_inventory_example_parses_without_warnings() -> None:
    items, warnings = load_inventory(Path(__file__).resolve().parent.parent / "config" / "inventory.example.json")
    assert {i.id for i in items} == {"whoami", "vaultwarden"} and warnings == []
    assert next(i for i in items if i.id == "vaultwarden").critical


def test_env_example_is_rejected_until_placeholders_are_replaced(tmp_path: Path) -> None:
    env: dict[str, str] = {}
    load_dotenv(Path(__file__).resolve().parent.parent / ".env.example", env)
    with pytest.raises(ConfigError):
        load_settings(env)                                       # placeholders must not pass as real values
    env.update(TELEGRAM_BOT_TOKEN=TOKEN, SUPER_ADMIN_IDS="1", DOCKER_GID="999", DATA_DIR=str(tmp_path), BACKUP_ROOT=str(tmp_path))
    s = load_settings(env)
    assert s.dry_run is True and s.updates_enabled is False       # safe defaults ship in the example


def test_migration_cli_dry_run_never_creates_the_production_database(tmp_path: Path) -> None:
    import sqlite3
    import subprocess
    import sys
    src = tmp_path / "tracker.db"
    c = sqlite3.connect(src)
    c.execute("CREATE TABLE operations (id INTEGER PRIMARY KEY, unit_id TEXT, status TEXT, started_at REAL, finished_at REAL, "
              "user_id INTEGER, dry_run INTEGER, from_version TEXT, to_version TEXT, summary TEXT, log TEXT)")
    c.execute("INSERT INTO operations VALUES (1,'web','success',1700000000,1700000100,5,0,'1.0','1.1','ok','')")
    c.commit()
    c.close()
    env = {"PATH": __import__("os").environ["PATH"], "PYTHONPATH": str(Path.cwd()), "TELEGRAM_BOT_TOKEN": TOKEN, "SUPER_ADMIN_IDS": "1",
           "DATA_DIR": str(tmp_path / "data"), "BACKUP_ROOT": str(tmp_path / "bk"), "LOG_DIR": str(tmp_path / "log"), "ENV_FILE": str(tmp_path / "none")}
    r = subprocess.run([sys.executable, "-m", "app.migrate_cli", "--tracker-db", str(src)], env=env, capture_output=True, text=True, cwd=tmp_path, check=False, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "DRY RUN" in r.stdout and "Dry run only" in r.stdout
    assert not (tmp_path / "data" / "gnode-ops.db").exists() and not (tmp_path / "bk").exists()
    none = subprocess.run([sys.executable, "-m", "app.migrate_cli"], env=env, capture_output=True, text=True, cwd=tmp_path, check=False, timeout=60)
    assert none.returncode == 2
    applied = subprocess.run([sys.executable, "-m", "app.migrate_cli", "--tracker-db", str(src), "--apply"], env=env, capture_output=True, text=True, cwd=tmp_path, check=False, timeout=60)
    assert applied.returncode == 0 and "APPLIED" in applied.stdout, applied.stderr
    assert (tmp_path / "data" / "gnode-ops.db").exists() and any((tmp_path / "bk").glob("legacy-sources-*/tracker.db"))
    again = subprocess.run([sys.executable, "-m", "app.migrate_cli", "--tracker-db", str(src), "--apply"], env=env, capture_output=True, text=True, cwd=tmp_path, check=False, timeout=60)
    assert again.returncode == 0, again.stderr
    assert "already_present=1" in again.stdout and "imported" not in again.stdout.split("update_operations:")[1].split("\n")[0]
    assert len(list((tmp_path / "bk").glob("legacy-sources-*"))) == 2, "every apply keeps its own untouched source copy"
    foreign = tmp_path / "foreign.db"
    f = sqlite3.connect(foreign)
    f.execute("CREATE TABLE operations (id INTEGER PRIMARY KEY, kind TEXT)")
    f.commit()
    f.close()
    bad = subprocess.run([sys.executable, "-m", "app.migrate_cli", "--tracker-db", str(foreign), "--apply"], env=env, capture_output=True, text=True, cwd=tmp_path, check=False, timeout=60)
    assert bad.returncode == 1 and "unit_id" in bad.stderr and "Traceback" not in bad.stderr
    assert len(list((tmp_path / "bk").glob("legacy-sources-*"))) == 2, "a rejected file must not even be copied"


def test_backups_are_not_sent_to_third_parties_unless_enabled(tmp_path: Path) -> None:
    base = {"TELEGRAM_BOT_TOKEN": TOKEN, "SUPER_ADMIN_IDS": "1", "DATA_DIR": str(tmp_path), "BACKUP_ROOT": str(tmp_path)}
    assert load_settings(base).backup.telegram_delivery is False
    assert load_settings({**base, "BACKUP_TELEGRAM_DELIVERY": "true"}).backup.telegram_delivery is True
