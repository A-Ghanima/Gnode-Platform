"""Local storage (primary destination) and a copy channel for an externally mounted destination (NAS/USB/NFS).

S3-compatible and remote (SFTP) channels are *not implemented yet*; they would implement `DeliveryChannel`.

Safety rules (audit rc1):
  * The backup root may not be a system directory or a home directory root -- retention deletes inside it, and
    ``BACKUP_ROOT=/`` (or ``/etc``, ``$HOME``) would turn that into host destruction. ``/backups``/``/data`` are fine.
  * ``chmod`` happens only *after* the resolved path is proven inside the root (never chmod through a symlink).
  * Retention deletion never follows symlinks: a symlinked artifact is unlinked itself; a path whose *parent*
    resolves outside the root is refused outright.
  * Artifacts and their copies are 0600, directories 0700.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import uuid
from pathlib import Path

from app.core.exceptions import ConfigError, DeliveryError, DiskFull
from app.infrastructure.storage.base import DeliveryReceipt

CHUNK = 1024 * 1024
_TARGET_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_DANGEROUS_ROOTS = frozenset({
    "/", "/etc", "/usr", "/var", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/proc", "/sys", "/dev",
    "/root", "/home", "/Users", "/opt", "/srv", "/mnt", "/media", "/tmp",  # noqa: S108 - denylist entry, not a temp file  # nosec B108
})


def _is_dangerous_root(resolved: Path) -> bool:
    s = str(resolved)
    if s in _DANGEROUS_ROOTS:
        return True
    parts = resolved.parts
    # A home directory itself (/home/alice, /Users/alice): retention must never own all of it.
    if len(parts) == 3 and parts[1] in ("home", "Users"):
        return True
    try:
        if resolved == Path.home().resolve():
            return True
    except (OSError, RuntimeError):
        pass
    return False


def _check_root(root: Path, what: str) -> Path:
    if not root.is_absolute():
        raise ConfigError(f"{what} must be an absolute path, got {root}")
    resolved = root.resolve()
    if _is_dangerous_root(resolved):
        raise ConfigError(
            f"refusing {what}={root}: that is a system/home directory and retention deletes inside the backup root; "
            "use a dedicated directory such as /backups")
    return resolved


class LocalStorage:
    """The backup root. Every path handed out is checked to stay inside it (no traversal, no symlink escape)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        _check_root(root, "BACKUP_ROOT")          # fail at construction, before anything is created/chmodded

    def ensure(self) -> None:
        if self.root.is_symlink():
            raise ConfigError(f"BACKUP_ROOT {self.root} is a symlink; refusing to follow it")
        self.root.mkdir(parents=True, exist_ok=True)
        resolved = _check_root(self.root, "BACKUP_ROOT")   # re-check after creation (symlinked parent etc.)
        os.chmod(resolved, 0o700)

    def target_dir(self, target_id: str) -> Path:
        if not _TARGET_ID.match(target_id):
            raise PermissionError(f"invalid backup target id {target_id!r}")
        d = self.root / target_id
        if d.is_symlink():
            raise PermissionError(f"backup target directory is a symlink: {d}")
        # Prove containment before mkdir/chmod: the parent chain must resolve inside the root.
        if not d.parent.resolve().is_relative_to(self.root.resolve()):
            raise PermissionError(f"path escapes the backup root: {d}")
        d.mkdir(parents=True, exist_ok=True)
        resolved = self.assert_inside(d)
        os.chmod(resolved, 0o700)
        return d

    def assert_inside(self, path: Path) -> Path:
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root.resolve()):
            raise PermissionError(f"path escapes the backup root: {path}")
        return resolved

    def free_bytes(self) -> int:
        probe = self.root if self.root.exists() else self.root.parent
        return shutil.disk_usage(probe).free

    def check_space(self, minimum: int, expected: int = 0) -> None:
        free = self.free_bytes()
        if free < max(minimum, expected):
            raise DiskFull(f"only {free // 2**20} MiB free in the backup volume (need {max(minimum, expected) // 2**20} MiB)")

    @staticmethod
    def fsync_file(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @staticmethod
    def fsync_dir(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def delete_artifact_files(self, path: Path) -> None:
        """Used only by retention. Never follows symlinks.

        The artifact's parent directory must resolve inside the root (a symlinked directory pointing out is
        refused, as before). If the artifact/manifest itself is a symlink, only the link is unlinked -- its
        target, wherever it points, is untouched.
        """
        parent = path.parent.resolve()
        if not parent.is_relative_to(self.root.resolve()):
            raise PermissionError(f"path escapes the backup root: {path}")
        for f in (path, path.with_name(path.name + ".manifest.json")):
            if f.is_symlink():
                f.unlink(missing_ok=True)
            elif f.exists():
                self.assert_inside(f)             # regular file: resolved location must be inside
                f.unlink(missing_ok=True)
        self.fsync_dir(parent)


class MountedDirChannel:
    """Copy to a directory that is mounted from elsewhere (external disk, NAS). Atomic: temp name, fsync, rename; then the
    copy is re-read and its checksum compared, so `verified=True` means the bytes on that volume match.

    The destination root must already exist (a missing mount must fail loudly, not silently create a local
    directory that looks like an off-host copy). The manifest sidecar is copied too when present, so the replica
    is verifiable on its own. Re-delivering an identical file is a no-op (idempotent redelivery).
    """

    timeout_seconds = 600.0        # assumed per-attempt bound for the engine's lock-TTL math

    def __init__(self, name: str, dest_root: Path) -> None:
        if not name or "/" in name or "\x00" in name:
            raise ConfigError(f"invalid destination name {name!r}")
        self.name = name
        self.dest_root = dest_root
        _check_root(dest_root, "mounted backup destination")

    def accepts(self, size: int) -> str | None:
        if self.dest_root.is_symlink() or not self.dest_root.is_dir():
            return f"destination {self.dest_root} is not available (not mounted?)"
        try:
            free = shutil.disk_usage(self.dest_root).free
        except OSError as e:
            return f"destination not available: {e.strerror}"
        return None if free > size * 1.05 + 10 * 2**20 else "destination volume is full"

    async def deliver(self, path: Path, *, key: str, sha256: str, size: int, caption: str) -> DeliveryReceipt:
        if self.dest_root.is_symlink() or not self.dest_root.is_dir():
            raise DeliveryError(f"destination {self.dest_root} is not available (not mounted?)")
        if not key or key.startswith("/") or "\x00" in key or ".." in Path(key).parts:
            raise DeliveryError("key escapes the destination root")
        dest = (self.dest_root / key).resolve()
        if not dest.is_relative_to(self.dest_root.resolve()):
            raise DeliveryError("key escapes the destination root")
        try:
            await asyncio.to_thread(self._copy, path, dest, sha256, size)
            manifest = path.with_name(path.name + ".manifest.json")
            if manifest.is_file() and not manifest.is_symlink():
                msha = hashlib.sha256(manifest.read_bytes()).hexdigest()
                await asyncio.to_thread(self._copy, manifest, dest.with_name(dest.name + ".manifest.json"),
                                        msha, manifest.stat().st_size)
        except OSError as e:
            raise DeliveryError(f"copy failed: {e.strerror or e}") from e
        return DeliveryReceipt(str(dest), True)

    @staticmethod
    def _sha256(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while chunk := f.read(CHUNK):
                h.update(chunk)
        return h.hexdigest()

    @classmethod
    def _copy(cls, src: Path, dest: Path, sha256: str, size: int) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(dest.parent, 0o700)
        if dest.is_file() and not dest.is_symlink() and dest.stat().st_size == size and cls._sha256(dest) == sha256:
            os.chmod(dest, 0o600)
            return                                   # idempotent: identical verified copy already there
        tmp = dest.with_name(f".{dest.name}.{os.getpid()}-{uuid.uuid4().hex[:8]}.partial")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            written = 0
            with os.fdopen(fd, "wb") as fo, open(src, "rb") as fi:
                while chunk := fi.read(CHUNK):
                    fo.write(chunk)
                    written += len(chunk)
                    if written > size:               # source grew under us / wrong size: never publish
                        raise OSError("source file is larger than its recorded size")
            if written != size:
                raise OSError(f"source file changed size during copy ({written} != {size})")
            LocalStorage.fsync_file(tmp)
            if cls._sha256(tmp) != sha256:
                raise OSError("checksum mismatch after copy")
            os.replace(tmp, dest)
            os.chmod(dest, 0o600)
            LocalStorage.fsync_dir(dest.parent)
        finally:
            tmp.unlink(missing_ok=True)
