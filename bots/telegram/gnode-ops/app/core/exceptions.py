"""Error taxonomy. Every error carries a stable `code` and a `retryable` flag so callers can decide
between retry-with-backoff and fail-fast without string matching."""

from __future__ import annotations

import asyncio
import sqlite3
from enum import StrEnum


class ErrorClass(StrEnum):
    TRANSIENT = "transient"        # network blip, timeout, lock contention: retry makes sense
    RATE_LIMIT = "rate_limit"      # retry after a delay
    AUTH = "auth"                  # credentials/permissions: retry will not help
    PERMANENT = "permanent"        # bad input, missing resource, corrupted data
    INTERNAL = "internal"          # bug


class GnodeError(Exception):
    code = "error"
    error_class = ErrorClass.PERMANENT

    @property
    def retryable(self) -> bool:
        return self.error_class in (ErrorClass.TRANSIENT, ErrorClass.RATE_LIMIT)


class ConfigError(GnodeError):
    code = "config"


class ValidationError(GnodeError):
    code = "validation"


class NotFound(GnodeError):
    code = "not_found"


class PermissionDenied(GnodeError):
    code = "permission_denied"
    error_class = ErrorClass.AUTH


class ConfirmationError(GnodeError):
    code = "confirmation"


class Busy(GnodeError):
    """Another operation holds the lock."""

    code = "busy"
    error_class = ErrorClass.TRANSIENT


class TransientError(GnodeError):
    code = "transient"
    error_class = ErrorClass.TRANSIENT


class RateLimited(GnodeError):
    code = "rate_limited"
    error_class = ErrorClass.RATE_LIMIT

    def __init__(self, message: str, retry_after: float = 30.0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class DatabaseError(GnodeError):
    code = "database"


class DatabaseCorrupt(DatabaseError):
    code = "database_corrupt"


class DockerError(GnodeError):
    code = "docker"


class DockerUnavailable(DockerError):
    code = "docker_unavailable"
    error_class = ErrorClass.TRANSIENT


class BackupError(GnodeError):
    code = "backup"


class BackupIntegrityError(BackupError):
    code = "backup_integrity"


class DumpFailed(BackupError):
    """The dump tool failed or produced an incomplete dump. Retrying once is reasonable (connection blips)."""

    code = "dump_failed"
    error_class = ErrorClass.TRANSIENT


class DiskFull(BackupError):
    code = "disk_full"


class DeliveryError(GnodeError):
    code = "delivery"
    error_class = ErrorClass.TRANSIENT


class DeliveryRejected(DeliveryError):
    """The destination refused the file for a reason retry cannot fix (too large, bad chat id, ...)."""

    code = "delivery_rejected"
    error_class = ErrorClass.PERMANENT


def classify(exc: BaseException) -> ErrorClass:
    """Map any exception to an ErrorClass."""
    if isinstance(exc, GnodeError):
        return exc.error_class
    if isinstance(exc, asyncio.TimeoutError | TimeoutError | ConnectionError):
        return ErrorClass.TRANSIENT
    if isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower():
        return ErrorClass.TRANSIENT
    if isinstance(exc, PermissionError):
        return ErrorClass.AUTH
    if isinstance(exc, OSError):
        # ENOSPC, EIO, ... are not fixed by retrying immediately
        return ErrorClass.PERMANENT
    return ErrorClass.INTERNAL
