"""Dumpers: one per target type. Each writes to the `out` path it is given (a `.partial` file) and raises on *any*
sign of an incomplete result. None of them uses a shell; argv is fixed and every variable part was validated in
`models.parse_targets`.

Consistency methods (recorded in every manifest):
  mariadb/mysql : `--single-transaction` (InnoDB consistent snapshot) + trailer check ("-- Dump completed")
  postgres      : `pg_dump --format=custom --file=` (snapshot isolation) + full pg_restore verify
  sqlite        : SQLite online-backup API (consistent even while the app writes, WAL included) + integrity_check
  files         : tar.gz, crash-consistent only (no application quiesce) -- documented limitation.
                  Symlinks/devices/fifos are NOT archived (a link entry is an extraction-escape vector and the
                  verifier rejects them); only regular files and directories are stored.

TLS (audit rc1): ``tls="default"`` (the default) means *required*: MariaDB ``--ssl --ssl-verify-server-cert``,
MySQL ``--ssl-mode=REQUIRED``, PostgreSQL ``PGSSLMODE=require``. Plaintext needs explicit ``tls="disabled"``
(e.g. a database on a private container network with no certificates). Note REQUIRED/require encrypt but do not
verify the server identity against a CA the operator configured; MariaDB additionally verifies the certificate.

Size/space caps: dumpers accept optional ``max_bytes``/``min_free_bytes`` (the engine passes them; older fakes
without them still work). Streaming output is capped *while* it is written and free space is re-checked during
the dump, so a runaway dump aborts instead of filling the volume. Thread-based dumpers (files/sqlite) take a
cooperative cancellation event: on timeout the worker is signalled and given a grace period to stop writing
before the failure is reported, instead of the old fire-and-forget thread that kept writing after "timeout".
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import os
import shutil
import sqlite3
import tarfile
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Protocol

from app.core.exceptions import BackupError, DumpFailed
from app.core.redaction import redact
from app.services.backup_manager.models import Target

CHUNK = 1024 * 1024
DEFAULT_MAX_BYTES = 64 * 1024**3
_MAX_ENTRIES = 1_000_000
_CANCEL_GRACE_SECONDS = 10.0


@dataclass(frozen=True)
class DumpResult:
    consistency: str
    tool: str


class Dumper(Protocol):
    async def dump(self, target: Target, out: Path, timeout: float, *,
                   max_bytes: int | None = None, min_free_bytes: int = 0) -> DumpResult: ...


def _clean_env(extra: dict[str, str]) -> dict[str, str]:
    """Child processes get PATH and the one secret they need, not our whole environment."""
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", **extra}


def _open_private(path: Path) -> int:
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)


def _check_space_during(directory: Path, min_free_bytes: int) -> None:
    if min_free_bytes > 0:
        try:
            free = shutil.disk_usage(directory).free
        except OSError:
            return
        if free < min_free_bytes:
            raise DumpFailed(f"aborting dump: only {free // 2**20} MiB free (minimum {min_free_bytes // 2**20} MiB)")


async def _run(argv: list[str], env: dict[str, str], timeout: float, stdout_to: Path | None = None,
               gzip_out: bool = False, max_bytes: int | None = None, min_free_bytes: int = 0,
               watch_path: Path | None = None) -> tuple[int, str, bytes, int]:
    """Run argv without a shell. Streams stdout to `stdout_to` (optionally gzip-compressed) in constant memory.
    Returns (returncode, stderr_tail, stdout_tail_uncompressed, uncompressed_bytes). Kills the process on
    timeout, on exceeding `max_bytes` (streamed or watched file), or on free space dropping below the floor."""
    cap = max_bytes if max_bytes is not None else DEFAULT_MAX_BYTES
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE if stdout_to else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE, env=env, stdin=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError as e:
        raise BackupError(f"required tool not found: {argv[0]}") from e

    tail = bytearray()
    total = 0
    err_tail = bytearray()
    abort: list[str] = []

    def kill(reason: str) -> None:
        if not abort:
            abort.append(reason)
        with contextlib.suppress(ProcessLookupError):
            proc.kill()

    async def pump_out() -> None:
        nonlocal total
        assert proc.stdout is not None and stdout_to is not None
        raw = os.fdopen(_open_private(stdout_to), "wb")
        fh = gzip.GzipFile(filename="", mode="wb", compresslevel=6, fileobj=raw) if gzip_out else raw
        written_checks = 0
        try:
            while chunk := await proc.stdout.read(CHUNK):
                fh.write(chunk)
                total += len(chunk)
                tail.extend(chunk)
                del tail[:-8192]
                if total > cap:
                    kill(f"dump exceeded the size cap ({cap // 2**20} MiB); aborting")
                    break
                written_checks += len(chunk)
                if written_checks >= 16 * CHUNK:
                    written_checks = 0
                    fh.flush()
                    if stdout_to.stat().st_size > cap:
                        kill(f"dump exceeded the size cap ({cap // 2**20} MiB); aborting")
                        break
                    try:
                        _check_space_during(stdout_to.parent, min_free_bytes)
                    except DumpFailed as e:
                        kill(str(e))
                        break
        finally:
            fh.close()
            if gzip_out:
                raw.close()

    async def pump_err() -> None:
        assert proc.stderr is not None
        while chunk := await proc.stderr.read(4096):
            err_tail.extend(chunk)
            del err_tail[:-4096]

    async def watch_file() -> None:
        assert watch_path is not None
        while proc.returncode is None:
            await asyncio.sleep(0.5)
            with contextlib.suppress(OSError):
                if watch_path.exists() and watch_path.stat().st_size > cap:
                    kill(f"dump exceeded the size cap ({cap // 2**20} MiB); aborting")
                    return
                try:
                    _check_space_during(watch_path.parent, min_free_bytes)
                except DumpFailed as e:
                    kill(str(e))
                    return

    tasks = [asyncio.create_task(pump_err())]
    if stdout_to:
        tasks.append(asyncio.create_task(pump_out()))
    if watch_path is not None:
        tasks.append(asyncio.create_task(watch_file()))
    try:
        await asyncio.wait_for(asyncio.gather(*tasks, proc.wait()), timeout=timeout)
    except TimeoutError as e:
        kill("timeout")
        await proc.wait()
        raise DumpFailed(f"{Path(argv[0]).name} timed out after {int(timeout)}s") from e
    except BaseException:
        kill("cancelled")
        await proc.wait()
        raise
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if abort and abort[0] not in ("timeout", "cancelled"):
        raise BackupError(abort[0])          # permanent: retrying would just fill the disk again
    assert proc.returncode is not None
    return proc.returncode, redact(err_tail.decode(errors="replace").strip()), bytes(tail), total


async def _run_thread[T](fn: Callable[[threading.Event], T], timeout: float, what: str) -> T:
    """Run a blocking dumper in a thread with cooperative cancellation on timeout/cancel."""
    cancel = threading.Event()
    task: asyncio.Task[T] = asyncio.ensure_future(asyncio.to_thread(fn, cancel))
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError) as e:
        cancel.set()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(task), timeout=_CANCEL_GRACE_SECONDS)
        if isinstance(e, asyncio.CancelledError):
            raise
        raise DumpFailed(f"{what} timed out after {int(timeout)}s") from e


class MariaDbDumper:
    async def dump(self, target: Target, out: Path, timeout: float, *,
                   max_bytes: int | None = None, min_free_bytes: int = 0) -> DumpResult:
        mariadb_bin = shutil.which("mariadb-dump")
        binary = mariadb_bin or shutil.which("mysqldump")
        if not binary:
            raise BackupError("neither mariadb-dump nor mysqldump is installed in this image")
        p = target.params
        argv = [binary, f"--host={p['host']}", f"--port={p['port']}", f"--user={p['user']}",
                "--single-transaction", "--quick", "--routines", "--triggers", "--events", "--hex-blob",
                "--default-character-set=utf8mb4"]
        if p.get("tls", "default") == "disabled":
            argv.append("--skip-ssl" if mariadb_bin else "--ssl-mode=DISABLED")
        elif mariadb_bin:
            argv += ["--ssl", "--ssl-verify-server-cert"]
        else:
            argv.append("--ssl-mode=REQUIRED")
        argv.append(p["database"])
        # password through MYSQL_PWD: it never appears in /proc/<pid>/cmdline
        rc, err, tail, total = await _run(argv, _clean_env({"MYSQL_PWD": target.secrets.get("password", "")}), timeout,
                                          stdout_to=out, gzip_out=True, max_bytes=max_bytes, min_free_bytes=min_free_bytes)
        if rc != 0:
            raise DumpFailed(f"{Path(binary).name} exited with {rc}: {err[-300:]}")
        if b"-- Dump completed" not in tail:
            raise DumpFailed("dump is incomplete: trailer '-- Dump completed' is missing")
        if total < 200:
            raise DumpFailed(f"dump is suspiciously small ({total} bytes)")
        os.chmod(out, 0o600)
        return DumpResult("single-transaction", Path(binary).name)


class PostgresDumper:
    async def dump(self, target: Target, out: Path, timeout: float, *,
                   max_bytes: int | None = None, min_free_bytes: int = 0) -> DumpResult:
        binary = shutil.which("pg_dump")
        if not binary:
            raise BackupError("pg_dump is not installed in this image")
        p = target.params
        sslmode = "disable" if p.get("tls", "default") == "disabled" else "require"
        # --file lets pg_dump write a seekable custom-format archive (stdout would produce one pg_restore can't random-access)
        argv = [binary, f"--host={p['host']}", f"--port={p['port']}", f"--username={p['user']}", f"--dbname={p['database']}",
                "--format=custom", "--no-password", f"--file={out}"]
        rc, err, _, _ = await _run(argv, _clean_env({"PGPASSWORD": target.secrets.get("password", ""),
                                                     "PGSSLMODE": sslmode}),
                                   timeout, max_bytes=max_bytes, min_free_bytes=min_free_bytes, watch_path=out)
        if rc != 0:
            raise DumpFailed(f"pg_dump exited with {rc}: {err[-300:]}")
        if not out.exists() or out.stat().st_size < 100:
            raise DumpFailed("pg_dump produced no usable output")
        os.chmod(out, 0o600)
        return DumpResult("snapshot (pg_dump custom format)", "pg_dump")


class SqliteDumper:
    async def dump(self, target: Target, out: Path, timeout: float, *,
                   max_bytes: int | None = None, min_free_bytes: int = 0) -> DumpResult:
        src = Path(target.params["path"])
        if not src.is_file():
            raise BackupError(f"sqlite database not found: {src}")
        cap = max_bytes if max_bytes is not None else DEFAULT_MAX_BYTES
        await _run_thread(lambda cancel: _sqlite_online_backup(src, out, cancel, cap, min_free_bytes),
                          timeout, "sqlite backup")
        os.chmod(out, 0o600)
        return DumpResult("sqlite online-backup API", f"sqlite {sqlite3.sqlite_version}")


def _sqlite_online_backup(src: Path, out_gz: Path, cancel: threading.Event, cap: int, min_free_bytes: int) -> None:
    tmpdir = Path(tempfile.mkdtemp(prefix=".sqlite-", dir=out_gz.parent))
    tmp = tmpdir / "copy.db"
    try:
        # Read-only connection: the backup API takes a read lock, so a running application (Vaultwarden, WAL) is never blocked
        # or modified. If the directory is read-only and no -shm exists SQLite cannot open WAL read-only; fall back to a
        # normal connection (still only reads).
        try:
            conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        except sqlite3.OperationalError:
            conn = sqlite3.connect(src, timeout=30)
        try:
            dst = sqlite3.connect(tmp)

            def progress(_status: int, _remaining: int, _total: int) -> None:
                if cancel.is_set():
                    raise DumpFailed("sqlite backup cancelled (timeout)")
                if tmp.exists() and tmp.stat().st_size > cap:
                    raise BackupError(f"sqlite backup exceeded the size cap ({cap // 2**20} MiB); aborting")

            try:
                conn.backup(dst, pages=256, progress=progress)
            finally:
                dst.close()
        finally:
            conn.close()
        if cancel.is_set():
            raise DumpFailed("sqlite backup cancelled (timeout)")
        chk = sqlite3.connect(tmp)
        try:
            chk.set_progress_handler(lambda: 1 if cancel.is_set() else 0, 10000)
            result = chk.execute("PRAGMA integrity_check").fetchall()
        finally:
            chk.close()
        if result != [("ok",)]:
            raise DumpFailed(f"source database failed integrity_check: {result[:3]}")
        _check_space_during(out_gz.parent, min_free_bytes)
        written = 0
        with open(tmp, "rb") as fi, os.fdopen(_open_private(out_gz), "wb") as raw, \
                gzip.GzipFile(filename="", mode="wb", compresslevel=6, fileobj=raw) as fo:
            while chunk := fi.read(CHUNK):
                if cancel.is_set():
                    raise DumpFailed("sqlite backup cancelled (timeout)")
                fo.write(chunk)
                written += len(chunk)
                if written > cap:
                    raise BackupError(f"sqlite backup exceeded the size cap ({cap // 2**20} MiB); aborting")
    except sqlite3.DatabaseError as e:
        raise DumpFailed(f"sqlite backup failed: {e}") from e
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


class FilesDumper:
    async def dump(self, target: Target, out: Path, timeout: float, *,
                   max_bytes: int | None = None, min_free_bytes: int = 0) -> DumpResult:
        paths = [Path(p) for p in target.params["paths"]]
        missing = [str(p) for p in paths if not p.exists()]
        if missing:
            raise BackupError(f"path(s) not found: {', '.join(missing)}")
        excludes: list[str] = list(target.params.get("excludes", []))
        cap = max_bytes if max_bytes is not None else DEFAULT_MAX_BYTES
        count = await _run_thread(lambda cancel: _tar_paths(paths, excludes, out, cancel, cap, min_free_bytes),
                                  timeout, "file archive")
        if not isinstance(count, int) or count == 0:
            raise DumpFailed("archive is empty (all files excluded or unreadable)")
        os.chmod(out, 0o600)
        return DumpResult("file copy (crash-consistent, application not quiesced)", "tar+gzip")


def _tar_paths(paths: list[Path], excludes: list[str], out: Path, cancel: threading.Event,
               cap: int, min_free_bytes: int) -> int:
    count = 0
    total_bytes = 0
    since_check = 0

    def keep(ti: tarfile.TarInfo) -> tarfile.TarInfo | None:
        nonlocal count, total_bytes, since_check
        if cancel.is_set():
            raise DumpFailed("file archive cancelled (timeout)")
        name = ti.name
        if any(fnmatch(name, pat) or fnmatch(Path(name).name, pat) for pat in excludes):
            return None
        if not (ti.isreg() or ti.isdir()):
            return None          # symlinks, sockets, fifos, devices are not backed up (see module docstring)
        if ti.isreg():
            count += 1
            total_bytes += ti.size
            since_check += ti.size
            if count > _MAX_ENTRIES:
                raise BackupError(f"archive exceeded the entry cap ({_MAX_ENTRIES}); aborting")
            if total_bytes > cap:
                raise BackupError(f"archive exceeded the size cap ({cap // 2**20} MiB uncompressed); aborting")
            if since_check >= 16 * CHUNK:
                since_check = 0
                if out.exists() and out.stat().st_size > cap:
                    raise BackupError(f"archive exceeded the size cap ({cap // 2**20} MiB); aborting")
                _check_space_during(out.parent, min_free_bytes)
        return ti

    with os.fdopen(_open_private(out), "wb") as raw, \
            tarfile.open(fileobj=raw, mode="w:gz", compresslevel=6) as tf:
        for p in paths:
            if cancel.is_set():
                raise DumpFailed("file archive cancelled (timeout)")
            # arcname is relative: the archive never contains absolute paths
            tf.add(p, arcname=str(p).lstrip("/"), recursive=True, filter=keep)
    return count


def default_dumpers() -> dict[str, Dumper]:
    maria = MariaDbDumper()
    return {"mariadb": maria, "mysql": maria, "postgres": PostgresDumper(), "sqlite": SqliteDumper(), "files": FilesDumper()}
