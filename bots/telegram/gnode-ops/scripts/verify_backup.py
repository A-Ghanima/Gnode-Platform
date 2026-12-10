#!/usr/bin/env python3
"""Verify (and optionally restore to a NEW directory) a Gnode backup artifact with the Python standard library only.

Why this exists: if the bot, its database or its image is gone, you must still be able to prove a backup is good and get data out.
This script reads the artifact and its `.manifest.json` sidecar, recomputes the SHA-256, then checks the content:

  sqlite  (*.sqlite3.gz)  decompress to a temp file, PRAGMA integrity_check, count tables
  mariadb (*.sql.gz)     read the whole gzip stream (CRC), look for dump markers
  files   (*.tar.gz)     read every entry, refuse absolute / '..' paths and link/device entries
  postgres (*.dump)      PGDMP header + `pg_restore --file=/dev/null` full decompression when pg_restore is
                         available; without it (or without a manifest checksum) verification FAILS -- a garbage
                         .dump must never print OK (audit rc1).

A manifest, when present, is cross-checked, not trusted: it must be a JSON object whose type matches the file
extension, whose size matches the file, whose sha256 matches the content, and whose artifact name (if given)
matches the file name. `--restore-to` is refused for types this script cannot restore (SQL/Postgres need a
database server) instead of creating an empty directory and claiming success. Decompression is size-capped.

    python3 verify_backup.py ARTIFACT [--restore-to NEW_DIR] [--max-decompressed-mb N]

Exit status: 0 verified, 1 verification failed, 2 usage error. It never touches a production database or path.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

CHUNK = 1 << 20
DEFAULT_MAX_DECOMPRESSED = 64 * 1024**3
MAX_ENTRIES = 1_000_000
EXT_TYPES = {".sqlite3.gz": "sqlite", ".sqlite.gz": "sqlite", ".sql.gz": "mariadb",
             ".tar.gz": "files", ".dump": "postgres"}
# manifest type -> acceptable extension-derived types (mysql dumps share the .sql.gz shape)
TYPE_ALIASES = {"mysql": "mariadb"}


class Bad(Exception):
    pass


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def type_from_name(name: str) -> str | None:
    for ext, kind in EXT_TYPES.items():
        if name.endswith(ext):
            return kind
    return None


def load_manifest(artifact: Path) -> dict[str, object] | None:
    mpath = artifact.with_name(artifact.name + ".manifest.json")
    if not mpath.is_file():
        return None
    try:
        if mpath.stat().st_size > 1024 * 1024:
            raise Bad("manifest is implausibly large (>1 MiB)")
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
    except ValueError as e:
        raise Bad(f"manifest is not valid JSON: {e}") from e
    except OSError as e:
        raise Bad(f"manifest cannot be read: {e}") from e
    if not isinstance(manifest, dict):
        raise Bad("manifest is not a JSON object")
    return manifest


def check_manifest(artifact: Path, manifest: dict[str, object], digest: str) -> str:
    """Cross-check the manifest against the actual file; return the verified backup type."""
    ext_type = type_from_name(artifact.name)
    raw_type = manifest.get("type")
    if not isinstance(raw_type, str) or raw_type not in ("mariadb", "mysql", "postgres", "sqlite", "files"):
        raise Bad(f"manifest type {raw_type!r} is missing or unknown")
    mtype = TYPE_ALIASES.get(raw_type, raw_type)
    if ext_type is None:
        raise Bad(f"cannot tell the backup type from the file name {artifact.name!r}")
    if mtype != ext_type:
        raise Bad(f"manifest type {raw_type!r} does not match the file extension (looks like {ext_type!r})")
    size = manifest.get("size_bytes")
    if not isinstance(size, int) or isinstance(size, bool) or size != artifact.stat().st_size:
        raise Bad(f"manifest size_bytes {size!r} does not match the file ({artifact.stat().st_size} bytes)")
    expected = manifest.get("sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        raise Bad("manifest sha256 is missing or malformed")
    if digest != expected:
        raise Bad(f"checksum mismatch (file {digest[:16]}…, manifest {expected[:16]}…)")
    name = manifest.get("artifact")
    if name is not None and name != artifact.name:
        raise Bad(f"manifest is for artifact {name!r}, not {artifact.name!r}")
    target = manifest.get("target")
    if target is not None and (not isinstance(target, str) or not target or "/" in target or ".." in target):
        raise Bad(f"manifest target {target!r} is malformed")
    if not artifact.name.startswith(f"{target}-") if isinstance(target, str) else False:
        raise Bad(f"manifest target {target!r} does not match the artifact name {artifact.name!r}")
    return raw_type


def check_sql(path: Path, cap: int) -> str:
    head = b""
    tail = b""
    total = 0
    try:
        with gzip.open(path, "rb") as f:
            while chunk := f.read(CHUNK):
                total += len(chunk)
                if total > cap:
                    raise Bad(f"decompressed size exceeds the cap ({cap // 2**20} MiB); raise --max-decompressed-mb if this is expected")
                if len(head) < 65536:
                    head += chunk[: 65536 - len(head)]
                tail = (tail + chunk)[-8192:]
    except (OSError, EOFError) as e:
        raise Bad(f"gzip stream is corrupt: {e}") from e
    if not any(m in head for m in (b"CREATE TABLE", b"-- MariaDB dump", b"-- MySQL dump")):
        raise Bad("no SQL dump header found")
    if b"-- Dump completed" not in tail:
        raise Bad("the dump has no completion marker (it may be truncated)")
    return "gzip stream intact; dump header and completion marker present"


def decompress_capped(path: Path, dest: Path, cap: int) -> None:
    total = 0
    try:
        with gzip.open(path, "rb") as fi, os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fo:
            while chunk := fi.read(CHUNK):
                total += len(chunk)
                if total > cap:
                    raise Bad(f"decompressed size exceeds the cap ({cap // 2**20} MiB); raise --max-decompressed-mb if this is expected")
                fo.write(chunk)
    except (OSError, EOFError) as e:
        raise Bad(f"gzip stream is corrupt: {e}") from e


def check_sqlite(path: Path, restore_to: Path | None, cap: int) -> str:
    with tempfile.TemporaryDirectory(prefix="verify-") as td:
        db = Path(td) / "restored.db"
        decompress_capped(path, db, cap)
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                res = conn.execute("PRAGMA integrity_check").fetchall()
                tables = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
            finally:
                conn.close()
        except sqlite3.DatabaseError as e:
            raise Bad(f"restored database is unreadable: {e}") from e
        if res != [("ok",)]:
            raise Bad(f"integrity_check failed: {res[:3]}")
        if tables == 0:
            raise Bad("restored database has no tables")
        if restore_to is not None:
            shutil.copy2(db, restore_to / "restored.db")
            os.chmod(restore_to / "restored.db", 0o600)
        return f"integrity_check ok; {tables} tables"


def check_files(path: Path, restore_to: Path | None, cap: int) -> str:
    count = 0
    total = 0
    try:
        with tarfile.open(path, "r:gz") as tf:
            for m in tf:
                count += 1
                if count > MAX_ENTRIES:
                    raise Bad(f"archive has more than {MAX_ENTRIES} entries")
                if m.name.startswith("/") or ".." in Path(m.name).parts:
                    raise Bad(f"archive contains an unsafe path: {m.name!r}")
                if m.issym() or m.islnk() or m.isdev() or m.isfifo():
                    raise Bad(f"archive contains a link/device entry, which is never restored: {m.name!r}")
                if not (m.isreg() or m.isdir()):
                    raise Bad(f"archive contains an unsupported entry type: {m.name!r}")
                if m.isreg():
                    total += m.size
                    if total > cap:
                        raise Bad(f"decompressed size exceeds the cap ({cap // 2**20} MiB); "
                                  "raise --max-decompressed-mb if this is expected")
                    fh = tf.extractfile(m)
                    if fh is not None:
                        while fh.read(CHUNK):
                            pass
    except (OSError, EOFError, tarfile.TarError) as e:
        raise Bad(f"archive is corrupt: {e}") from e
    if count == 0:
        raise Bad("archive is empty")
    if restore_to is not None:
        try:
            with tarfile.open(path, "r:gz") as tf:
                tf.extractall(restore_to, filter="data")          # rejects absolute paths, '..', devices and unsafe links
        except (OSError, EOFError, tarfile.TarError) as e:
            raise Bad(f"archive extraction failed: {e}") from e
    return f"archive readable end to end; {count} entries, {total} bytes uncompressed"


def check_postgres(path: Path, has_manifest: bool) -> str:
    with path.open("rb") as f:
        magic = f.read(5)
    if magic != b"PGDMP":
        raise Bad("not a PostgreSQL custom-format archive (missing PGDMP header); refusing to call this a backup")
    binary = shutil.which("pg_restore")
    if not binary:
        if not has_manifest:
            raise Bad("no manifest checksum and pg_restore is not installed: nothing about this .dump can be verified")
        raise Bad("pg_restore is not installed, so the archive content cannot be verified "
                  "(checksum alone does not prove the data section is intact); install postgresql-client and retry")
    try:
        proc = subprocess.run([binary, "--file=/dev/null", "--no-owner", str(path)],
                              capture_output=True, text=True, timeout=3600, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Bad(f"pg_restore could not run: {e}") from e
    if proc.returncode != 0:
        raise Bad(f"pg_restore full decompression failed: {proc.stderr.strip()[-300:]}")
    return "pg_restore decompressed the full archive to /dev/null"


def verify(artifact: Path, restore_to: Path | None, max_decompressed: int = DEFAULT_MAX_DECOMPRESSED) -> str:
    if artifact.is_symlink():
        raise Bad("artifact is a symlink; refusing to verify through it")
    try:
        if not artifact.is_file() or artifact.stat().st_size == 0:
            raise Bad("artifact is missing or empty")
    except OSError as e:
        raise Bad(f"artifact cannot be read: {e}") from e
    cap = max(1, max_decompressed)
    manifest = load_manifest(artifact)
    try:
        digest = sha256(artifact)
    except OSError as e:
        raise Bad(f"artifact cannot be read: {e}") from e
    if manifest is not None:
        kind = check_manifest(artifact, manifest, digest)
        note = "sha256 matches manifest"
    else:
        kind = type_from_name(artifact.name)
        if kind is None:
            raise Bad(f"cannot tell the backup type from {artifact.name!r} and there is no manifest")
        note = "NO manifest: checksum could not be compared, content checked only"
    if restore_to is not None and kind not in ("sqlite", "files"):
        raise Bad(f"--restore-to is not supported for {kind} backups (they need a database server; see docs/BACKUP.md); "
                  "nothing was extracted")
    if restore_to is not None:
        try:
            if restore_to.exists() and any(restore_to.iterdir()):
                raise Bad(f"{restore_to} is not empty; restore only goes into a new, empty directory")
            restore_to.mkdir(parents=True, exist_ok=True)
            os.chmod(restore_to, 0o700)
        except OSError as e:
            raise Bad(f"restore directory cannot be prepared: {e}") from e
    if kind in ("mariadb", "mysql"):
        detail = check_sql(artifact, cap)
    elif kind == "sqlite":
        detail = check_sqlite(artifact, restore_to, cap)
    elif kind == "files":
        detail = check_files(artifact, restore_to, cap)
    elif kind == "postgres":
        detail = check_postgres(artifact, manifest is not None)
    else:
        raise Bad(f"unknown backup type {kind!r}")
    return f"{note}; {detail}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("artifact", type=Path)
    ap.add_argument("--restore-to", type=Path, help="extract into this NEW empty directory (never a live path)")
    ap.add_argument("--max-decompressed-mb", type=int, default=DEFAULT_MAX_DECOMPRESSED // 2**20,
                    help="decompression size cap in MiB (default: %(default)s)")
    args = ap.parse_args(argv)
    if args.max_decompressed_mb <= 0:
        ap.error("--max-decompressed-mb must be positive")
    try:
        print("OK  " + verify(args.artifact, args.restore_to, args.max_decompressed_mb * 2**20))
        return 0
    except Bad as e:
        print(f"FAIL  {e}", file=sys.stderr)
        return 1
    except (OSError, tarfile.TarError, sqlite3.DatabaseError) as e:
        print(f"FAIL  {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
