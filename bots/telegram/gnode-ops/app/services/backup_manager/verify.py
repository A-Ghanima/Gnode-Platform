"""Artifact verification and isolated restore tests.

Levels (recorded and shown to the user; never overstated):
  full        sqlite, files: the artifact is actually restored into a throw-away directory and checked
  structural  mariadb/mysql/postgres: checksum + full decompression + content markers. For PostgreSQL that means
              `pg_restore --file=/dev/null`, which decompresses and renders *every* data block -- not `--list`,
              which only reads the table of contents and happily passes a corrupt data section (audit rc1).
              A restore into a disposable database server is documented in BACKUP.md but not automated here.

Decompression is capped while streaming (gzip/tar bombs abort instead of filling the disk), tar link/device/fifo
entries are rejected, and verification has a timeout.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import os
import shutil
import sqlite3
import tarfile
import tempfile
import time
from pathlib import Path

from app.core.exceptions import BackupIntegrityError
from app.services.backup_manager.dumpers import CHUNK, _clean_env, _run

SQL_HEAD_MARKERS = (b"CREATE TABLE", b"-- MariaDB dump", b"-- MySQL dump")
DEFAULT_MAX_DECOMPRESSED = 64 * 1024**3
_MAX_ENTRIES = 1_000_000


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _verify_sql_gz(path: Path, cap: int) -> str:
    head = b""
    tail = b""
    total = 0
    try:
        with gzip.open(path, "rb") as f:          # reading to EOF validates the gzip CRC
            while chunk := f.read(CHUNK):
                total += len(chunk)
                if total > cap:
                    raise BackupIntegrityError(f"decompressed size exceeds the cap ({cap // 2**20} MiB)")
                if len(head) < 65536:
                    head += chunk[: 65536 - len(head)]
                tail = (tail + chunk)[-8192:]
    except (OSError, EOFError) as e:
        raise BackupIntegrityError(f"gzip stream is corrupt: {e}") from e
    if not any(m in head for m in SQL_HEAD_MARKERS):
        raise BackupIntegrityError("does not look like a SQL dump (no CREATE TABLE / dump header)")
    if b"-- Dump completed" not in tail:
        raise BackupIntegrityError("SQL dump is truncated (trailer missing)")
    return f"{total} bytes of valid SQL, trailer present"


def _decompress_capped(path: Path, dest: Path, cap: int) -> int:
    total = 0
    try:
        with gzip.open(path, "rb") as fi, os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fo:
            while chunk := fi.read(CHUNK):
                total += len(chunk)
                if total > cap:
                    raise BackupIntegrityError(f"decompressed size exceeds the cap ({cap // 2**20} MiB)")
                fo.write(chunk)
    except (OSError, EOFError) as e:
        raise BackupIntegrityError(f"gzip stream is corrupt: {e}") from e
    return total


def _verify_sqlite_gz(path: Path, cap: int, deadline: float) -> str:
    with tempfile.TemporaryDirectory(prefix=".verify-", dir=path.parent) as td:
        db = Path(td) / "restored.db"
        _decompress_capped(path, db, cap)
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
                res = conn.execute("PRAGMA integrity_check").fetchall()
                tables = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
            finally:
                conn.close()
        except sqlite3.DatabaseError as e:
            raise BackupIntegrityError(f"restored database is unreadable: {e}") from e
        if res != [("ok",)]:
            raise BackupIntegrityError(f"restored database failed integrity_check: {res[:3]}")
        if tables == 0:
            raise BackupIntegrityError("restored database has no tables")
        return f"restored into a temp copy; integrity_check ok; {tables} tables"


def _check_tar_member(m: tarfile.TarInfo) -> None:
    if m.name.startswith("/") or ".." in Path(m.name).parts:
        raise BackupIntegrityError(f"archive contains an unsafe path: {m.name!r}")
    if m.issym() or m.islnk() or m.isdev() or m.isfifo():
        raise BackupIntegrityError(f"archive contains a link/device entry, which is never restored: {m.name!r}")
    if not (m.isreg() or m.isdir()):
        raise BackupIntegrityError(f"archive contains an unsupported entry type: {m.name!r}")


def _verify_tar_gz(path: Path, cap: int) -> str:
    count = 0
    total = 0
    try:
        with tarfile.open(path, "r:gz") as tf:
            for m in tf:                            # iterating reads/decompresses the whole stream
                count += 1
                if count > _MAX_ENTRIES:
                    raise BackupIntegrityError(f"archive has more than {_MAX_ENTRIES} entries")
                _check_tar_member(m)
                if m.isreg():
                    total += m.size
                    if total > cap:
                        raise BackupIntegrityError(f"decompressed size exceeds the cap ({cap // 2**20} MiB)")
                    fh = tf.extractfile(m)
                    if fh is not None:
                        while fh.read(CHUNK):
                            pass
    except (OSError, EOFError, tarfile.TarError) as e:
        raise BackupIntegrityError(f"archive is corrupt: {e}") from e
    if count == 0:
        raise BackupIntegrityError("archive is empty")
    return f"archive readable end to end; {count} entries, {total} bytes uncompressed"


async def _verify_pg(path: Path, timeout: float) -> str:
    with open(path, "rb") as f:
        magic = f.read(5)
    if magic != b"PGDMP":
        raise BackupIntegrityError("not a PostgreSQL custom-format archive (missing PGDMP header)")
    binary = shutil.which("pg_restore")
    if not binary:
        raise BackupIntegrityError("pg_restore is not installed; cannot verify a PostgreSQL archive")
    # --file=/dev/null renders the full SQL script, decompressing every data block. --list alone only
    # reads the TOC and would pass an archive whose data section is corrupt.
    rc, err, _, _ = await _run([binary, "--file=/dev/null", "--no-owner", str(path)], _clean_env({}),
                               timeout, stdout_to=None)
    if rc != 0:
        raise BackupIntegrityError(f"pg_restore full decompression failed: {err[-300:]}")
    return "pg_restore decompressed the full archive to /dev/null"


async def verify_file(path: Path, target_type: str, expected_sha256: str | None = None, *,
                      timeout: float = 600.0, max_decompressed_bytes: int = DEFAULT_MAX_DECOMPRESSED) -> str:
    """Raise BackupIntegrityError if the file is not a good backup; return a human description if it is."""
    if path.is_symlink():
        raise BackupIntegrityError("artifact is a symlink; refusing to verify through it")
    if not path.is_file():
        raise BackupIntegrityError("file is missing")
    if path.stat().st_size == 0:
        raise BackupIntegrityError("file is empty")
    cap = max(1, max_decompressed_bytes)
    deadline = time.monotonic() + timeout
    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    try:
        digest = await asyncio.wait_for(asyncio.to_thread(sha256_file, path), timeout=remaining())
        if expected_sha256 and digest != expected_sha256:
            raise BackupIntegrityError("checksum mismatch: the file changed since it was created")
        if target_type in ("mariadb", "mysql"):
            detail = await asyncio.wait_for(asyncio.to_thread(_verify_sql_gz, path, cap), timeout=remaining())
        elif target_type == "sqlite":
            detail = await asyncio.wait_for(asyncio.to_thread(_verify_sqlite_gz, path, cap, deadline), timeout=remaining())
        elif target_type == "files":
            detail = await asyncio.wait_for(asyncio.to_thread(_verify_tar_gz, path, cap), timeout=remaining())
        elif target_type == "postgres":
            detail = await _verify_pg(path, remaining())
        else:
            raise BackupIntegrityError(f"unknown target type {target_type}")
    except TimeoutError as e:
        raise BackupIntegrityError(f"verification timed out after {int(timeout)}s") from e
    return f"sha256 ok; {detail}"


def restore_into(path: Path, target_type: str, dest: Path, *,
                 max_decompressed_bytes: int = DEFAULT_MAX_DECOMPRESSED) -> str:
    """Restore into a *new/empty* directory (never production). sqlite -> dest/restored.db ; files -> extracted tree."""
    if dest.exists() and any(dest.iterdir()):
        raise BackupIntegrityError(f"{dest} is not empty; restore only goes into a new, empty directory")
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    cap = max(1, max_decompressed_bytes)
    if target_type == "sqlite":
        _decompress_capped(path, dest / "restored.db", cap)
        return str(dest / "restored.db")
    if target_type == "files":
        _verify_tar_gz(path, cap)                  # validate every entry before extracting anything
        try:
            with tarfile.open(path, "r:gz") as tf:
                tf.extractall(dest, filter="data")     # 'data' filter rejects absolute paths, '..', device files, bad links
        except (OSError, EOFError, tarfile.TarError) as e:
            raise BackupIntegrityError(f"archive extraction failed: {e}") from e
        return str(dest)
    raise BackupIntegrityError(f"{target_type} cannot be restored without a database server; see docs/BACKUP.md")
