"""Backup domain types and target loading/validation.

Targets come from an *infrastructure inventory* file (`config/backup_targets.json`). Secrets are never in that file:
it names the environment variables that hold them (`password_env`), and values are resolved at run time.
Every value that ends up in an argv or a path is validated here first.

Validation is strict on purpose (audit rc1): JSON types are not coerced silently -- ``bool("false")`` is True in
Python, a bare string where a list is expected iterates character by character, and ``True`` is an ``int``. All of
those used to pass. ``*_env`` names may not point at the application's own secrets (bot/GitHub/Docker tokens):
naming ``TELEGRAM_BOT_TOKEN`` as a database password plus an attacker-chosen host would exfiltrate it. Legitimate
database password names containing ``PASSWORD`` (``NEXTCLOUD_DB_PASSWORD``) stay allowed.

TLS defaults to ``"default"`` = *required* (see dumpers.py); ``"disabled"`` must be chosen explicitly, e.g. for a
database reachable only over a private container network with no certificates.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from app.core.exceptions import ConfigError

TARGET_TYPES = ("mariadb", "mysql", "postgres", "sqlite", "files")
KINDS = ("database", "application", "config")
EXT = {"mariadb": ".sql.gz", "mysql": ".sql.gz", "postgres": ".dump", "sqlite": ".sqlite3.gz", "files": ".tar.gz"}
_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,252}$")
_IDENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.$-]{0,127}$")
_ENVNAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_CONTAINER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

# Environment names a target may never reference: the app's own credentials. Prefix rules cover
# TELEGRAM_BOT_TOKEN, GITHUB_TOKEN, DOCKERHUB_TOKEN/PASSWORD/USER, DOCKER_*; suffix rules cover generic
# token/secret/key names. *_PASSWORD is deliberately NOT denied (that is what a DB password env is called).
_DENIED_ENV_PREFIXES = ("TELEGRAM", "GITHUB", "DOCKER")
_DENIED_ENV_SUFFIXES = ("_TOKEN", "_SECRET", "_API_KEY", "_PRIVATE_KEY", "_ACCESS_KEY")
_DENIED_ENV_EXACT = frozenset({"TOKEN", "SECRET", "API_KEY", "PRIVATE_KEY", "PASSWORD", "MYSQL_PWD", "PGPASSWORD"})

_COMMON_KEYS = {"id", "type", "kind", "description", "critical", "enabled", "dependents"}
_DB_KEYS = {"host", "port", "tls", "user", "user_env", "database", "database_env", "password_env"}
_TYPE_KEYS = {"mariadb": _DB_KEYS, "mysql": _DB_KEYS, "postgres": _DB_KEYS, "sqlite": {"path"}, "files": {"paths", "excludes"}}


@dataclass(frozen=True)
class Target:
    id: str
    type: str
    kind: str
    description: str = ""
    critical: bool = False
    enabled: bool = True
    params: Mapping[str, Any] = field(default_factory=dict)       # non-secret, validated
    secrets: Mapping[str, str] = field(default_factory=dict, repr=False)  # resolved from the environment
    dependents: tuple[str, ...] = ()                              # containers to stop before a manual restore (docs only)

    @property
    def ext(self) -> str:
        return EXT[self.type]


@dataclass(frozen=True)
class TargetResult:
    target_id: str
    status: str                  # success | failed | skipped
    artifact_id: int | None = None
    size_bytes: int = 0
    error: str = ""
    seconds: float = 0.0
    delivery: dict[str, str] = field(default_factory=dict)   # destination -> delivered|failed|skipped

    @property
    def delivery_failed(self) -> bool:
        return any(v == "failed" for v in self.delivery.values())


@dataclass(frozen=True)
class JobResult:
    job_id: int
    operation_id: int
    status: str                  # success | partial | failed | cancelled
    results: tuple[TargetResult, ...]


@dataclass(frozen=True)
class RestorePlan:
    artifact_id: int
    target_id: str
    integrity_ok: bool
    integrity_detail: str
    steps: tuple[str, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class RestoreTestResult:
    artifact_id: int
    level: str                   # full | structural
    ok: bool
    detail: str


def _bool_field(raw: Any, default: bool, where: str) -> bool:
    """Strict boolean: JSON true/false, 0/1, or an explicit 'true'/'false' string. Never bool('false')."""
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str) and raw.strip().lower() in ("true", "false", "yes", "no", "on", "off", "1", "0"):
        return raw.strip().lower() in ("true", "yes", "on", "1")
    raise ConfigError(f"{where}: must be true or false, got {raw!r}")


def _str_field(raw: Any, where: str, *, max_len: int = 500, default: str | None = None) -> str:
    if raw is None and default is not None:
        return default
    if not isinstance(raw, str):
        raise ConfigError(f"{where}: must be a string")
    if len(raw) > max_len or "\x00" in raw:
        raise ConfigError(f"{where}: too long or contains NUL")
    return raw


def _check_env_name(raw: Any, where: str) -> str:
    if not isinstance(raw, str) or not _ENVNAME.match(raw):
        raise ConfigError(f"{where}: must be an environment variable name")
    if raw in _DENIED_ENV_EXACT or raw.startswith(_DENIED_ENV_PREFIXES) or raw.endswith(_DENIED_ENV_SUFFIXES):
        raise ConfigError(f"{where}: {raw} names an application credential, not a database credential; refusing to reference it")
    return raw


def _check_path(raw: Any, name: str, roots: list[PurePosixPath]) -> str:
    if not isinstance(raw, str) or not raw.startswith("/"):
        raise ConfigError(f"{name}: path must be absolute")
    if "\x00" in raw or "\n" in raw or ".." in PurePosixPath(raw).parts:
        raise ConfigError(f"{name}: path must not contain '..'")
    p = PurePosixPath(os.path.normpath(raw))
    if str(p) == "/":
        raise ConfigError(f"{name}: refusing to back up the filesystem root")
    if roots and not any(p == r or r in p.parents for r in roots):
        raise ConfigError(f"{name}: {raw} is outside allowed_roots")
    return str(p)


def parse_targets(doc: Mapping[str, Any], env: Mapping[str, str]) -> list[Target]:
    if not isinstance(doc, Mapping) or not isinstance(doc.get("targets"), list):
        raise ConfigError("backup targets file must be {\"targets\": [...]}")
    unknown_top = set(doc) - {"targets", "allowed_roots"}
    if unknown_top:
        raise ConfigError(f"unknown top-level key(s): {', '.join(sorted(map(str, unknown_top)))}")
    if len(doc["targets"]) > 512:
        raise ConfigError("too many backup targets (>512)")
    raw_roots = doc.get("allowed_roots", [])
    if not isinstance(raw_roots, list) or not all(isinstance(r, str) for r in raw_roots):
        raise ConfigError("allowed_roots must be a list of absolute path strings")
    roots: list[PurePosixPath] = []
    for r in raw_roots:
        if not r.startswith("/") or ".." in PurePosixPath(r).parts or "\x00" in r:
            raise ConfigError(f"allowed_roots: {r!r} is not a clean absolute path")
        root = PurePosixPath(os.path.normpath(r))
        if str(root) == "/":
            raise ConfigError("allowed_roots must not contain '/' (that allows every path on the host)")
        roots.append(root)
    out: list[Target] = []
    seen: set[str] = set()
    for i, t in enumerate(doc["targets"]):
        tid = t.get("id", "") if isinstance(t, Mapping) else ""
        where = f"targets[{i}] ({tid or '?'})"
        if not isinstance(t, Mapping) or not isinstance(tid, str) or not _ID.match(tid):
            raise ConfigError(f"{where}: id must match {_ID.pattern}")
        if tid in seen:
            raise ConfigError(f"{where}: duplicate id")
        seen.add(tid)
        ttype = t.get("type")
        if ttype not in TARGET_TYPES:
            raise ConfigError(f"{where}: type must be one of {TARGET_TYPES}")
        kind = t.get("kind", "database" if ttype != "files" else "application")
        if kind not in KINDS:
            raise ConfigError(f"{where}: kind must be one of {KINDS}")
        unknown = set(t) - _COMMON_KEYS - _TYPE_KEYS[ttype]
        if "password" in unknown:
            raise ConfigError(f"{where}: password_env (an environment variable name) is required; passwords never go in this file")
        if unknown:
            raise ConfigError(f"{where}: unknown key(s) {', '.join(sorted(map(str, unknown)))} (typo? refusing to guess)")
        params: dict[str, Any] = {}
        secrets: dict[str, str] = {}
        if ttype in ("mariadb", "mysql", "postgres"):
            host = t.get("host", "")
            if not isinstance(host, str) or not _HOST.match(host) or ".." in host or host.endswith((".", "-")):
                raise ConfigError(f"{where}: invalid host")
            port = t.get("port", 5432 if ttype == "postgres" else 3306)
            if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
                raise ConfigError(f"{where}: invalid port")
            tls = t.get("tls", "default")          # secure by default; plaintext must be explicit
            if tls not in ("disabled", "default"):
                raise ConfigError(f"{where}: tls must be 'disabled' or 'default'")
            params.update(host=host, port=port, tls=tls)
            for key in ("user", "database"):
                lit, envn = t.get(key), t.get(f"{key}_env")
                if lit is not None and envn is not None:
                    raise ConfigError(f"{where}: give only one of {key} / {key}_env")
                if envn is not None:
                    val = env.get(_check_env_name(envn, f"{where}.{key}_env"), "")
                elif lit is not None:
                    val = _str_field(lit, f"{where}.{key}", max_len=128)
                else:
                    raise ConfigError(f"{where}: {key} or {key}_env is required")
                if not val:
                    raise ConfigError(f"{where}: {key} is empty (is the environment variable set?)")
                if not _IDENT.match(val):
                    raise ConfigError(f"{where}: {key} has characters that are not allowed")
                params[key] = val
            if t.get("password_env") is None:
                raise ConfigError(f"{where}: password_env (an environment variable name) is required; passwords never go in this file")
            pw_env = _check_env_name(t.get("password_env"), f"{where}.password_env")
            params["password_env"] = pw_env
            secrets["password"] = env.get(pw_env, "")
        elif ttype == "sqlite":
            params["path"] = _check_path(t.get("path"), f"{where}.path", roots)
        else:  # files
            paths = t.get("paths")
            if not isinstance(paths, list) or not paths or len(paths) > 256:
                raise ConfigError(f"{where}: paths must be a non-empty list of at most 256 paths")
            params["paths"] = list(dict.fromkeys(_check_path(p, f"{where}.paths", roots) for p in paths))
            excludes = t.get("excludes", [])
            if isinstance(excludes, str) or not isinstance(excludes, list) or len(excludes) > 512 or \
                    not all(isinstance(e, str) and e and len(e) <= 256 and "\x00" not in e and "\n" not in e for e in excludes):
                raise ConfigError(f"{where}: excludes must be a list of non-empty pattern strings")
            params["excludes"] = list(excludes)
        dependents_raw = t.get("dependents", [])
        if isinstance(dependents_raw, str) or not isinstance(dependents_raw, list) or \
                not all(isinstance(d, str) and _CONTAINER.match(d) for d in dependents_raw):
            raise ConfigError(f"{where}: dependents must be a list of container names")
        out.append(Target(
            id=tid, type=ttype, kind=kind,
            description=_str_field(t.get("description"), f"{where}.description", default=""),
            critical=_bool_field(t.get("critical"), False, f"{where}.critical"),
            enabled=_bool_field(t.get("enabled"), True, f"{where}.enabled"),
            params=params, secrets=secrets, dependents=tuple(dependents_raw),
        ))
    return out


def load_targets(path: Path, env: Mapping[str, str]) -> list[Target]:
    try:
        if not path.is_file():
            raise ConfigError(f"backup targets file not found: {path}")
        if path.stat().st_size > 1024 * 1024:
            raise ConfigError("backup targets file is implausibly large (>1 MiB)")
        doc = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"backup targets file is not valid JSON: {e}") from e
    except OSError as e:
        raise ConfigError(f"backup targets file cannot be read: {e}") from e
    if not isinstance(doc, dict):
        raise ConfigError("backup targets file must be a JSON object")
    return parse_targets(doc, env)
