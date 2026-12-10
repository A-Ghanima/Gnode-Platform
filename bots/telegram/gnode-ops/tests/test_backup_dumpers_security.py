from __future__ import annotations

import gzip
import os
from pathlib import Path

import pytest

from app.core.exceptions import BackupError, ConfigError, DumpFailed
from app.infrastructure.storage.local import LocalStorage
from app.services.backup_manager.dumpers import MariaDbDumper, PostgresDumper
from app.services.backup_manager.models import Target, parse_targets
from tests.backup_helpers import fake_binary, targets_doc

GOOD_SQL = 'echo "-- MariaDB dump"; echo "CREATE TABLE t (id int);"; i=0; while [ $i -lt 20 ]; do echo "INSERT INTO t VALUES ($i);"; i=$((i+1)); done; '
ENV = {"NC_U": "nextcloud", "NC_PW": "s3cret-pw-value", "NC_DB": "nextcloud"}


def tgt(**p: object) -> Target:
    params = {"host": "db", "port": 3306, "user": "u", "database": "d", "tls": "disabled", **p}
    return Target(id="nc", type="mariadb", kind="database", params=params, secrets={"password": "s3cret-pw-value"})


@pytest.fixture
def bindir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "bin"
    d.mkdir()
    monkeypatch.setenv("PATH", f"{d}:/usr/bin:/bin")
    monkeypatch.setenv("SOME_OTHER_SECRET", "leak-me-if-you-can")
    return d


async def test_good_dump_is_gzipped_and_password_only_in_env_not_argv(bindir: Path, tmp_path: Path) -> None:
    fake_binary(bindir, "mariadb-dump", f'echo "$@" > "$(dirname "$0")/argv.txt"; echo "PW=$MYSQL_PWD" > "$(dirname "$0")/env.txt"; '
                f'env > "$(dirname "$0")/fullenv.txt"; {GOOD_SQL} echo "-- Dump completed on 2026-01-01"')
    out = tmp_path / "o.partial"
    res = await MariaDbDumper().dump(tgt(), out, 10)
    assert res.consistency == "single-transaction"
    assert b"Dump completed" in gzip.decompress(out.read_bytes())
    argv = (bindir / "argv.txt").read_text()
    assert "s3cret-pw-value" not in argv and "--single-transaction" in argv and "--host=db" in argv and "--skip-ssl" in argv
    assert "PW=s3cret-pw-value" in (bindir / "env.txt").read_text()
    assert "leak-me-if-you-can" not in (bindir / "fullenv.txt").read_text(), "child must not inherit the parent's environment"


async def test_pipeline_failure_is_not_masked__old_bug_B2(bindir: Path, tmp_path: Path) -> None:
    # exits non-zero after writing partial output: the old `mysqldump | gzip` would have stored a valid .gz and said "done"
    fake_binary(bindir, "mariadb-dump", f'{GOOD_SQL} echo "mariadb-dump: Got error: 2013: Lost connection" >&2; exit 2')
    with pytest.raises(DumpFailed, match=r"exited with 2.*Lost connection"):
        await MariaDbDumper().dump(tgt(), tmp_path / "o.partial", 10)


async def test_exit_zero_without_trailer_is_rejected(bindir: Path, tmp_path: Path) -> None:
    fake_binary(bindir, "mariadb-dump", GOOD_SQL)           # killed mid-way but exit 0 (e.g. OOM-killed wrapper): no trailer
    with pytest.raises(DumpFailed, match="trailer"):
        await MariaDbDumper().dump(tgt(), tmp_path / "o.partial", 10)


async def test_tiny_output_rejected(bindir: Path, tmp_path: Path) -> None:
    fake_binary(bindir, "mariadb-dump", 'echo "-- Dump completed"')
    with pytest.raises(DumpFailed, match="small"):
        await MariaDbDumper().dump(tgt(), tmp_path / "o.partial", 10)


async def test_timeout_kills_the_process(bindir: Path, tmp_path: Path) -> None:
    fake_binary(bindir, "mariadb-dump", 'echo $$ > "$(dirname "$0")/pid.txt"; sleep 30')
    with pytest.raises(DumpFailed, match="timed out"):
        await MariaDbDumper().dump(tgt(), tmp_path / "o.partial", 0.5)
    pid = int((bindir / "pid.txt").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_error_messages_do_not_contain_the_password(bindir: Path, tmp_path: Path) -> None:
    fake_binary(bindir, "mariadb-dump", 'echo "Access denied for user using password: s3cret-pw-value password=s3cret-pw-value" >&2; exit 1')
    with pytest.raises(DumpFailed) as e:
        await MariaDbDumper().dump(tgt(), tmp_path / "o.partial", 10)
    assert "s3cret-pw-value" not in str(e.value)


async def test_missing_tool_is_a_clear_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(BackupError, match=r"is installed|not installed"):
        await MariaDbDumper().dump(tgt(), tmp_path / "o", 5)
    with pytest.raises(BackupError, match="pg_dump"):
        await PostgresDumper().dump(tgt(), tmp_path / "o", 5)


async def test_postgres_uses_file_output_and_pgpassword_env(bindir: Path, tmp_path: Path) -> None:
    fake_binary(bindir, "pg_dump", 'echo "$@" > "$(dirname "$0")/argv.txt"; echo "PG=$PGPASSWORD" > "$(dirname "$0")/env.txt"; '
                'for a in "$@"; do case "$a" in --file=*) f="${a#--file=}"; head -c 500 /dev/zero > "$f";; esac; done')
    t = Target(id="immich-db", type="postgres", kind="database", secrets={"password": "pgpw123456"},
               params={"host": "immich_postgres", "port": 5432, "user": "postgres", "database": "immich", "tls": "disabled"})
    out = tmp_path / "o.partial"
    await PostgresDumper().dump(t, out, 10)
    argv = (bindir / "argv.txt").read_text()
    assert "--format=custom" in argv and f"--file={out}" in argv and "pgpw123456" not in argv
    assert "PG=pgpw123456" in (bindir / "env.txt").read_text()


# ---------------------------------------------------------------- inventory validation: injection & traversal
def test_valid_inventory_resolves_secrets_from_env_not_from_file() -> None:
    ts = {t.id: t for t in parse_targets(targets_doc(), ENV)}
    assert ts["nc-db"].secrets["password"] == "s3cret-pw-value"
    assert ts["nc-db"].params["user"] == "nextcloud" and ts["nc-db"].kind == "database"
    assert "s3cret-pw-value" not in repr(ts["nc-db"])


@pytest.mark.parametrize("field,value", [
    ("host", "db; rm -rf /"), ("host", "db$(id)"), ("host", "-oProxyCommand=x"), ("host", ""), ("host", "a b"),
    ("user", "root`id`"), ("database", "x;DROP"), ("database", "--all-databases"),
])
def test_command_injection_attempts_rejected(field: str, value: str) -> None:
    t = {"id": "x", "type": "mariadb", "host": "db", "user": "u", "database": "d", "password_env": "PW"}
    t[field] = value
    with pytest.raises(ConfigError):
        parse_targets({"targets": [t]}, {"PW": "x"})


def test_env_sourced_values_are_validated_too() -> None:
    with pytest.raises(ConfigError, match="not allowed"):
        parse_targets(targets_doc(), {**ENV, "NC_DB": "nextcloud; id"})


@pytest.mark.parametrize("bad", ["../etc/passwd", "/srv/data/../../etc/shadow", "relative/path", "/etc/shadow", "/srv/data\x00/x"])
def test_path_traversal_rejected(bad: str) -> None:
    with pytest.raises(ConfigError):
        parse_targets({"allowed_roots": ["/srv/data"], "targets": [{"id": "f", "type": "files", "paths": [bad]}]}, {})
    with pytest.raises(ConfigError):
        parse_targets({"allowed_roots": ["/srv/data"], "targets": [{"id": "s", "type": "sqlite", "path": bad}]}, {})


@pytest.mark.parametrize("bad_id", ["../x", "A B", "", "x/y", "-x", "a" * 80])
def test_bad_target_ids_rejected(bad_id: str) -> None:
    with pytest.raises(ConfigError):
        parse_targets({"targets": [{"id": bad_id, "type": "sqlite", "path": "/a"}]}, {})


def test_password_literal_in_inventory_is_refused_and_duplicates_too() -> None:
    with pytest.raises(ConfigError, match="password_env"):
        parse_targets({"targets": [{"id": "x", "type": "mariadb", "host": "h", "user": "u", "database": "d", "password": "plaintext"}]}, {})
    with pytest.raises(ConfigError, match="duplicate"):
        parse_targets({"targets": [{"id": "x", "type": "sqlite", "path": "/a"}, {"id": "x", "type": "sqlite", "path": "/b"}]}, {})
    with pytest.raises(ConfigError, match="type"):
        parse_targets({"targets": [{"id": "x", "type": "shell", "cmd": "id"}]}, {})


def test_storage_refuses_paths_outside_root_and_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "bk"
    st = LocalStorage(root)
    st.ensure()
    with pytest.raises(PermissionError):
        st.assert_inside(tmp_path / "elsewhere" / "x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    with pytest.raises(PermissionError):
        st.assert_inside(root / "link" / "file")
    victim = outside / "important.txt"
    victim.write_text("keep")
    with pytest.raises(PermissionError):
        st.delete_artifact_files(root / "link" / "important.txt")
    assert victim.exists()
    assert (root.stat().st_mode & 0o777) == 0o700


def test_storage_target_dir_is_private(tmp_path: Path) -> None:
    st = LocalStorage(tmp_path / "bk")
    st.ensure()
    assert (st.target_dir("db1").stat().st_mode & 0o777) == 0o700
