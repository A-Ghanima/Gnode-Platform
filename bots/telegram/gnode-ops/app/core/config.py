"""Central, validated configuration.

* One place reads the environment. No other module touches `os.environ`.
* Every secret can come from `NAME` or from a file via `NAME_FILE` (Docker/Compose secrets).
* All problems are collected and reported together *before* anything starts. Secret values are never printed.
* There are no insecure production defaults: the bot token and at least one super-admin id are mandatory.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.exceptions import ConfigError

TOKEN_RE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,}$")
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
PLACEHOLDER_RE = re.compile(r"(?i)(change.?me|your[_-]|example|placeholder|xxxx|<.*>)")
LANGS = ("en", "ar")
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


def load_dotenv(path: Path, environ: dict[str, str]) -> None:
    """Minimal .env reader (no variable expansion). Existing environment wins. Warns via exception only on bad perms of secrets? No:
    permission checks are done by the deployment docs; this function only reads."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        environ.setdefault(key.strip(), val)


@dataclass(frozen=True)
class BackupSettings:
    targets_file: Path
    daily_at: str = "02:00"
    schedule_enabled: bool = True
    keep_last: int = 7
    keep_days: int = 30
    min_free_bytes: int = 1_000_000_000
    min_interval_minutes: int = 60       # a *scheduled* run is skipped if the target was backed up more recently
    job_timeout_seconds: int = 3600
    dump_attempts: int = 2
    telegram_delivery: bool = False      # opt-in: artifacts are not encrypted, so they are not sent to a third party by default
    telegram_max_bytes: int = 49 * 1024 * 1024  # Bot API upload limit is 50 MB; stay under it


@dataclass(frozen=True)
class AlertThresholds:
    cpu_percent: float = 90.0
    memory_percent: float = 90.0
    disk_percent: float = 90.0
    battery_percent: float = 20.0  # low-battery alert at/below this while discharging


@dataclass(frozen=True)
class Settings:
    telegram_token: str = field(repr=False)
    super_admin_ids: tuple[int, ...]
    timezone: str
    language: str
    data_dir: Path
    backup_root: Path
    log_dir: Path
    log_level: str
    dry_run: bool
    allow_groups: bool
    allowed_group_ids: tuple[int, ...]
    confirmation_ttl_seconds: int
    docker_host: str | None
    gnode_root: Path | None
    updates_enabled: bool
    scan_interval_minutes: int
    github_token: str | None = field(repr=False, default=None)
    dockerhub_user: str | None = None
    dockerhub_token: str | None = field(repr=False, default=None)
    backup: BackupSettings = field(default_factory=lambda: BackupSettings(Path("config/backup_targets.json")))
    alerts: AlertThresholds = field(default_factory=AlertThresholds)
    environ: Mapping[str, str] = field(repr=False, default_factory=dict)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "gnode-ops.db"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def heartbeat_path(self) -> Path:
        return self.data_dir / "heartbeat"

    def public_summary(self) -> dict[str, Any]:
        """Safe to log: no secrets."""
        return {
            "timezone": self.timezone, "language": self.language, "dry_run": self.dry_run,
            "super_admins": len(self.super_admin_ids), "allow_groups": self.allow_groups,
            "updates_enabled": self.updates_enabled, "docker_host_set": bool(self.docker_host),
            "backup_daily_at": self.backup.daily_at, "github_token_set": bool(self.github_token),
            "data_dir": str(self.data_dir), "backup_root": str(self.backup_root),
        }


def read_secret(env: Mapping[str, str], name: str) -> str | None:
    """`NAME` wins; otherwise the content of the file named by `NAME_FILE`."""
    val = env.get(name)
    if val:
        return val.strip()
    fpath = env.get(f"{name}_FILE")
    if fpath:
        p = Path(fpath)
        if not p.is_file():
            raise ConfigError(f"{name}_FILE points to a missing file")
        return p.read_text(encoding="utf-8").strip() or None
    return None


def _bool(env: Mapping[str, str], name: str, default: bool, errors: list[str]) -> bool:
    raw = env.get(name)
    if raw is None:
        return default
    low = raw.strip().lower()
    if low in _TRUE:
        return True
    if low in _FALSE:
        return False
    errors.append(f"{name} must be true/false")
    return default


def strict_bool(value: object, name: str = "value") -> bool:
    """Parse a JSON/env boolean strictly: only real bools and recognised strings.

    ``bool("false")`` is True, so config files that carry ``"false"`` as a string must go
    through here (inventory / backup-target parsers: use this, never ``bool(x)``)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in _TRUE:
            return True
        if low in _FALSE:
            return False
    raise ConfigError(f"{name} must be true or false, got {value!r}")


def validate_docker_host(raw: str | None) -> str | None:
    """Validate DOCKER_HOST. Plaintext tcp:// is only allowed to loopback, a private address,
    or a single-label container name (the socket-proxy service): the Docker API over plaintext
    TCP to a routable host is unauthenticated root on that host. Use ssh:// or TLS instead."""
    if raw is None or not raw.strip():
        return None
    host = raw.strip()
    if any(c in host for c in " \t\r\n\x00"):
        raise ConfigError("DOCKER_HOST must not contain whitespace")
    parts = urlsplit(host)
    scheme = parts.scheme.lower()
    if scheme in ("unix", "npipe"):
        if not parts.path:
            raise ConfigError(f"DOCKER_HOST {scheme}:// needs a socket path")
        return host
    if scheme == "ssh":
        if not parts.hostname:
            raise ConfigError("DOCKER_HOST ssh:// needs a host")
        return host
    if scheme == "tcp":
        name = parts.hostname or ""
        if not name:
            raise ConfigError("DOCKER_HOST tcp:// needs a host")
        try:
            ip = ipaddress.ip_address(name)
        except ValueError:
            if "." in name:  # a routable DNS name over plaintext: refuse
                raise ConfigError(
                    "DOCKER_HOST tcp:// to a routable host is plaintext and unauthenticated; "
                    "use ssh://, a unix socket, or the socket-proxy container name") from None
        else:
            if not (ip.is_loopback or ip.is_private or ip.is_link_local):
                raise ConfigError(
                    "DOCKER_HOST tcp:// to a public address is plaintext and unauthenticated; use ssh:// instead")
        return host
    raise ConfigError(f"DOCKER_HOST scheme {scheme or '(none)'!r} is not supported (unix, npipe, ssh, or tcp to the socket proxy)")


def _int(env: Mapping[str, str], name: str, default: int, errors: list[str], lo: int = 0, hi: int = 10**9) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        val = int(raw)
    except ValueError:
        errors.append(f"{name} must be an integer")
        return default
    if not lo <= val <= hi:
        errors.append(f"{name} must be between {lo} and {hi}")
        return default
    return val


def _id_list(env: Mapping[str, str], name: str, errors: list[str]) -> tuple[int, ...]:
    raw = env.get(name, "").strip()
    if not raw:
        return ()
    out: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not re.fullmatch(r"-?\d{1,20}", part):
            errors.append(f"{name} must be a comma-separated list of numeric Telegram ids")
            return ()
        out.append(int(part))
    return tuple(dict.fromkeys(out))


def load_settings(env: Mapping[str, str]) -> Settings:
    errors: list[str] = []

    token = None
    try:
        token = read_secret(env, "TELEGRAM_BOT_TOKEN")
    except ConfigError as e:
        errors.append(str(e))
    if not token:
        errors.append("TELEGRAM_BOT_TOKEN (or TELEGRAM_BOT_TOKEN_FILE) is required")
    elif PLACEHOLDER_RE.search(token) or not TOKEN_RE.match(token):
        errors.append("TELEGRAM_BOT_TOKEN does not look like a real bot token")

    admins = _id_list(env, "SUPER_ADMIN_IDS", errors)
    if not admins and not any("SUPER_ADMIN_IDS" in e for e in errors):
        errors.append("SUPER_ADMIN_IDS is required (numeric Telegram user ids, comma separated); usernames are not accepted")
    if any(i <= 0 for i in admins):
        errors.append("SUPER_ADMIN_IDS must contain positive user ids (not group ids)")

    tz = env.get("TZ", "Africa/Cairo").strip() or "Africa/Cairo"
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        errors.append(f"TZ {tz!r} is not a valid IANA time zone (example: Africa/Cairo)")

    lang = env.get("BOT_LANGUAGE", "en").strip().lower()
    if lang not in LANGS:
        errors.append(f"BOT_LANGUAGE must be one of {LANGS}")
        lang = "en"

    level = env.get("LOG_LEVEL", "INFO").strip().upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        errors.append("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")
        level = "INFO"

    data_dir = Path(env.get("DATA_DIR", "/data"))
    backup_root = Path(env.get("BACKUP_ROOT", "/backups"))
    log_dir = Path(env.get("LOG_DIR", str(data_dir / "logs")))
    if not data_dir.is_absolute() or not backup_root.is_absolute():
        errors.append("DATA_DIR and BACKUP_ROOT must be absolute paths")

    updates_enabled = _bool(env, "UPDATES_ENABLED", False, errors)
    root_raw = env.get("GNODE_ROOT", "").strip()
    gnode_root = Path(root_raw) if root_raw else None
    if updates_enabled and (gnode_root is None or not gnode_root.is_absolute()):
        errors.append("UPDATES_ENABLED=true requires GNODE_ROOT (absolute host path of the compose projects)")

    daily_at = env.get("BACKUP_DAILY_AT", "02:00").strip()
    if not HHMM_RE.match(daily_at):
        errors.append("BACKUP_DAILY_AT must be HH:MM (24h)")
        daily_at = "02:00"
    keep_last = _int(env, "BACKUP_KEEP_LAST", 7, errors, 1, 1000)
    keep_days = _int(env, "BACKUP_KEEP_DAYS", 30, errors, 1, 3650)
    backup = BackupSettings(
        targets_file=Path(env.get("BACKUP_TARGETS_FILE", "config/backup_targets.json")),
        daily_at=daily_at,
        schedule_enabled=_bool(env, "BACKUP_SCHEDULE_ENABLED", True, errors),
        keep_last=keep_last,
        keep_days=keep_days,
        min_free_bytes=_int(env, "BACKUP_MIN_FREE_MB", 1000, errors, 0, 10**7) * 1024 * 1024,
        min_interval_minutes=_int(env, "BACKUP_MIN_INTERVAL_MINUTES", 60, errors, 0, 10**5),
        job_timeout_seconds=_int(env, "BACKUP_JOB_TIMEOUT_SECONDS", 3600, errors, 30, 86400),
        dump_attempts=_int(env, "BACKUP_DUMP_ATTEMPTS", 2, errors, 1, 5),
        telegram_delivery=_bool(env, "BACKUP_TELEGRAM_DELIVERY", False, errors),
        telegram_max_bytes=_int(env, "BACKUP_TELEGRAM_MAX_MB", 49, errors, 1, 2000) * 1024 * 1024,
    )
    alerts = AlertThresholds(
        cpu_percent=float(_int(env, "ALERT_CPU_PERCENT", 90, errors, 1, 100)),
        memory_percent=float(_int(env, "ALERT_MEMORY_PERCENT", 90, errors, 1, 100)),
        disk_percent=float(_int(env, "ALERT_DISK_PERCENT", 90, errors, 1, 100)),
        battery_percent=float(_int(env, "ALERT_BATTERY_PERCENT", 20, errors, 1, 100)),
    )

    gh = hub_tok = None
    try:
        gh = read_secret(env, "GITHUB_TOKEN")
        hub_tok = read_secret(env, "DOCKERHUB_TOKEN")
    except ConfigError as e:
        errors.append(str(e))

    # Every value is parsed (and its error collected) BEFORE this check: a typo in any of
    # these must fail startup loudly, never silently fall back to a default.
    dry_run = _bool(env, "DRY_RUN", True, errors)          # safe by default
    allow_groups = _bool(env, "ALLOW_GROUPS", False, errors)
    allowed_group_ids = _id_list(env, "ALLOWED_GROUP_IDS", errors)
    if allow_groups and not allowed_group_ids:
        errors.append("ALLOW_GROUPS=true requires ALLOWED_GROUP_IDS (numeric group ids); groups are never open to all chats")
    confirmation_ttl = _int(env, "CONFIRMATION_TTL_SECONDS", 120, errors, 15, 3600)
    scan_interval = _int(env, "SCAN_INTERVAL_MINUTES", 360, errors, 15, 10080)   # minimum 15, everywhere
    try:
        docker_host = validate_docker_host(env.get("DOCKER_HOST"))
    except ConfigError as e:
        errors.append(str(e))
        docker_host = None

    if errors:
        raise ConfigError("Invalid configuration:\n  - " + "\n  - ".join(errors))

    assert token is not None
    return Settings(
        telegram_token=token,
        super_admin_ids=admins,
        timezone=tz,
        language=lang,
        data_dir=data_dir,
        backup_root=backup_root,
        log_dir=log_dir,
        log_level=level,
        dry_run=dry_run,
        allow_groups=allow_groups,
        allowed_group_ids=allowed_group_ids,
        confirmation_ttl_seconds=confirmation_ttl,
        docker_host=docker_host,
        gnode_root=gnode_root,
        updates_enabled=updates_enabled,
        scan_interval_minutes=scan_interval,
        github_token=gh,
        dockerhub_user=env.get("DOCKERHUB_USERNAME") or None,
        dockerhub_token=hub_tok,
        backup=backup,
        alerts=alerts,
        environ=dict(env),
    )
