"""scripts/verify_backup.py checked against artifacts produced by the real backup engine, and against damaged copies."""

from __future__ import annotations

import gzip
import importlib.util
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from app.core.permissions import Actor, Role
from app.infrastructure.database.db import Database
from app.services.backup_manager.models import Target
from tests.backup_helpers import ScriptedDumper, make_engine, make_sqlite, sql_target

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "verify_backup.py"
BOSS = Actor(1, Role.SUPER_ADMIN, "b")


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("verify_backup", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def artifacts(db: Database, tmp: Path) -> dict[str, Path]:
    src = tmp / "vw" / "db.sqlite3"
    src.parent.mkdir()
    make_sqlite(src, rows=20).close()
    files = tmp / "app"
    files.mkdir()
    (files / "a.txt").write_text("hello")
    targets = [Target(id="vw", type="sqlite", kind="database", params={"path": str(src)}),
               Target(id="app", type="files", kind="application", params={"paths": [str(files)], "excludes": []}),
               sql_target("db1")]
    eng = make_engine(db, tmp / "bk", targets, dumpers={"mariadb": ScriptedDumper()})  # type: ignore[dict-item]
    from app.services.backup_manager.dumpers import default_dumpers
    eng.dumpers = {**default_dumpers(), "mariadb": ScriptedDumper()}                    # type: ignore[dict-item]
    res = await eng.run(BOSS)
    assert res.status == "success", res
    rows = await db.fetchall("SELECT target_id, path FROM backup_artifacts")
    return {r["target_id"]: Path(r["path"]) for r in rows}


async def test_script_accepts_real_artifacts_and_restores_into_a_new_directory(db: Database, tmp_path: Path) -> None:
    art = await artifacts(db, tmp_path)
    mod = load()
    for tid in ("vw", "app", "db1"):
        assert mod.verify(art[tid], None).startswith("sha256 matches manifest")
    out = tmp_path / "restored"
    mod.verify(art["vw"], out)
    assert sqlite3.connect(out / "restored.db").execute("SELECT COUNT(*) FROM vault").fetchone()[0] == 20
    out2 = tmp_path / "restored-files"
    mod.verify(art["app"], out2)
    assert any(p.name == "a.txt" and p.read_text() == "hello" for p in out2.rglob("a.txt"))


async def test_script_rejects_damage_truncation_and_nonempty_restore_dir(db: Database, tmp_path: Path) -> None:
    art = await artifacts(db, tmp_path)
    mod = load()
    flipped = tmp_path / "flip"
    flipped.mkdir()
    for tid in ("vw", "db1"):
        copy = flipped / art[tid].name
        data = bytearray(art[tid].read_bytes())
        data[len(data) // 2] ^= 0xFF
        copy.write_bytes(bytes(data))
        (flipped / (copy.name + ".manifest.json")).write_bytes(Path(str(art[tid]) + ".manifest.json").read_bytes())
        with pytest.raises(mod.Bad, match="checksum mismatch"):
            mod.verify(copy, None)
    # a truncated dump with a *matching* checksum (e.g. the dump tool died but the file was recorded) is still refused
    bad = tmp_path / "trunc.sql.gz"
    with gzip.open(bad, "wb") as f:
        f.write(b"-- MariaDB dump\nCREATE TABLE t (id int);\nINSERT INTO t VALUES (1);\n")
    with pytest.raises(mod.Bad, match="completion marker"):
        mod.verify(bad, None)
    with pytest.raises(mod.Bad, match="not empty"):
        mod.verify(art["vw"], tmp_path)                             # existing non-empty directory
    with pytest.raises(mod.Bad, match="missing or empty"):
        mod.verify(tmp_path / "nope.sqlite.gz", None)


async def test_script_cli_exit_codes_and_no_third_party_imports(db: Database, tmp_path: Path) -> None:
    art = await artifacts(db, tmp_path)
    ok = subprocess.run([sys.executable, "-I", str(SCRIPT), str(art["vw"])], capture_output=True, text=True, check=False)
    assert ok.returncode == 0 and ok.stdout.startswith("OK")
    missing = subprocess.run([sys.executable, "-I", str(SCRIPT), str(tmp_path / "x.sqlite.gz")], capture_output=True, text=True, check=False)
    assert missing.returncode == 1 and "FAIL" in missing.stderr
    usage = subprocess.run([sys.executable, "-I", str(SCRIPT)], capture_output=True, text=True, check=False)
    assert usage.returncode == 2
    stdlib = set(sys.stdlib_module_names)
    imports = {line.split()[1].split(".")[0] for line in SCRIPT.read_text().splitlines() if line.startswith(("import ", "from "))}
    assert imports - {"__future__"} <= stdlib, imports - stdlib
