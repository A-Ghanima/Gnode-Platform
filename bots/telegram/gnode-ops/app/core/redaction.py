"""Secret redaction and structured JSON logging. Used on *every* path that writes text somewhere durable:
logs, error messages shown in Telegram, audit details, notification bodies."""

from __future__ import annotations

import json
import logging
import logging.handlers
import re
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

REDACTED = "[REDACTED]"

_TOKEN_PATTERNS = [
    re.compile(r"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{30,}"),         # Telegram bot token (also inside /bot<token>/ URLs)
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),            # GitHub tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bdckr_pat_[A-Za-z0-9_-]{10,}\b"),            # Docker Hub PAT
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                       # AWS access key id
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    # JWT (header.payload.signature, base64url); header almost always starts eyJ
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b"),
]
# scheme://user:password@host
_URL_CREDS = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@")
# Authorization: <scheme> <value>  (any scheme: Bearer/Basic/Token/Digest/...), before the generic KV rule
# so the scheme word is not mistaken for the value.
_AUTH_HEADER = re.compile(r"(?i)\b(authorization\s*[:=]\s*)(?:bearer|basic|token|digest|negotiate)?\s*[^\s\"',;]+")
# Cookie / Set-Cookie: the whole value is session material.
_COOKIE = re.compile(r"(?i)\b((?:set-)?cookie\s*[:=]\s*)[^\r\n]+")
# echo/printf "user:pass" | chpasswd  (and chpasswd <<< user:pass) -- the legacy pattern
_CHPASSWD = re.compile(
    r"(?i)(\b(?:echo|printf)\s+[\"']?[^\s:\"'|]+:)[^\s\"'|]+([\"']?\s*\|\s*(?:sudo\s+)?chpasswd\b)"
    r"|(\bchpasswd\b[^\n]*?<<<\s*[\"']?[^\s:\"'|]+:)[^\s\"'|]+"
)
# KEY="value with spaces" / KEY='value with spaces' where the key looks sensitive (before unquoted KV)
_KV_QUOTED = re.compile(
    r"""(?ix)
    (?P<key>[A-Za-z0-9_.-]*(?:token|password|passwd|pwd|secret|api[_-]?key|authorization|bearer|credential|private[_-]?key|session|cookie)[A-Za-z0-9_.-]*)
    (?P<sep>["']?\s*[=:]\s*)
    (?P<q>["'])
    (?P<val>[^"']*)
    (?P=q)
    """
)
# KEY=value / key: value / "key": "value" where the key looks sensitive
_KV = re.compile(
    r"""(?ix)
    (?P<key>[A-Za-z0-9_.-]*(?:token|password|passwd|pwd|secret|api[_-]?key|authorization|bearer|credential|private[_-]?key|session|cookie)[A-Za-z0-9_.-]*)
    (?P<sep>["']?\s*[=:]\s*["']?)
    (?P<val>[^\s"',;}&]+)
    """
)
# "user: hunter2" / "username: hunter2" -- a bare credential pair in prose/logs
_USER_PAIR = re.compile(r"(?i)\b(user(?:name)?\s*:\s*)(?!\[REDACTED\])[^\s,;]+")
# mysql/mariadb style "-pSECRET" (no space) and "-p SECRET" (spaced, only in a mysql-ish command)
_DASH_P = re.compile(r"(?<=\s)-p(?=\S{3,})\S+")
_DASH_P_SPACED = re.compile(r"(?i)(\b(?:mysqldump|mysql|mariadb-dump|mariadb|mysqladmin)\b[^\n]*?\s-p\s+)(?!\[REDACTED\])\S+")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")

_SENSITIVE_KEY = re.compile(
    r"(?i)(token|password|passwd|pwd|secret|api[_-]?key|authorization|credential|private[_-]?key|cookie|session)"
)


def redact(text: str) -> str:
    """Return `text` with secrets replaced by [REDACTED]. Idempotent."""
    if not text:
        return text
    for p in _TOKEN_PATTERNS:
        text = p.sub(REDACTED, text)
    text = _URL_CREDS.sub(lambda m: f"{m.group(1)}{m.group(2)}:{REDACTED}@", text)
    text = _CHPASSWD.sub(lambda m: f"{m.group(1) or m.group(3)}{REDACTED}{m.group(2) or ''}", text)
    text = _AUTH_HEADER.sub(lambda m: f"{m.group(1)}{REDACTED}", text)
    text = _COOKIE.sub(lambda m: f"{m.group(1)}{REDACTED}", text)
    text = _BEARER.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    text = _KV_QUOTED.sub(lambda m: f"{m.group('key')}{m.group('sep')}{m.group('q')}{REDACTED}{m.group('q')}", text)
    text = _KV.sub(lambda m: f"{m.group('key')}{m.group('sep')}{REDACTED}", text)
    text = _USER_PAIR.sub(lambda m: f"{m.group(1)}{REDACTED}", text)
    text = _DASH_P_SPACED.sub(lambda m: f"{m.group(1)}{REDACTED}", text)
    text = _DASH_P.sub(f"-p{REDACTED}", text)
    return text


def redact_obj(obj: Any, _key: str = "") -> Any:
    """Recursively redact strings; values under sensitive-looking keys are replaced entirely."""
    if isinstance(obj, Mapping):
        return {str(k): redact_obj(v, str(k)) for k, v in obj.items()}
    if isinstance(obj, list | tuple | set | frozenset):
        return [redact_obj(v, _key) for v in obj]
    if isinstance(obj, bytes):
        return redact(obj.decode(errors="replace"))
    if isinstance(obj, str):
        return REDACTED if _key and _SENSITIVE_KEY.search(_key) else redact(obj)
    return obj


def safe_exc(exc: BaseException, limit: int = 300) -> str:
    """Short, redacted, single-line description of an exception, safe for chat and logs."""
    msg = redact(f"{type(exc).__name__}: {exc}").replace("\n", " ")
    return msg if len(msg) <= limit else msg[: limit - 1] + "…"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "event": redact(record.getMessage()),
        }
        fields = getattr(record, "fields", None)
        if fields:
            data.update(redact_obj(fields))
        if record.exc_info:
            data["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(data, ensure_ascii=False, default=str)


def setup_logging(level: str = "INFO", log_dir: Path | None = None, max_bytes: int = 5_000_000, backups: int = 5) -> None:
    """JSON logs to stdout and, if `log_dir` is given, to a size-rotated file (bounded disk use)."""
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                log_dir / "gnode-ops.log", maxBytes=max_bytes, backupCount=backups, encoding="utf-8"
            )
        )
    fmt = JsonFormatter()
    for h in handlers:
        h.setFormatter(fmt)
    root = logging.getLogger()
    root.handlers[:] = handlers
    root.setLevel(level.upper())
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("aiogram").setLevel(logging.INFO)


def ev(log: logging.Logger, event: str, level: int = logging.INFO, **fields: Any) -> None:
    """Structured log helper: `ev(log, "backup.done", target="x", bytes=12)`."""
    log.log(level, event, extra={"fields": fields})
