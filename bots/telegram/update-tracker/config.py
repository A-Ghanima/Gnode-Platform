"""Configuration and inventory loading."""
import copy
import json
import os
import re
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")
GH_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
KINDS = {"service", "base_image", "custom"}

DEFAULTS = {
    "server_name": "Gnode",
    "dry_run": True,
    "allowed_user_ids": [],
    "database_path": "/data/tracker.db",
    "heartbeat_path": "/data/heartbeat",
    "inventory_path": "inventory.json",
    "backup_dir": "${GNODE_ROOT}/backups/update-tracker",
    "disabled_services": [],
    "scan": {"interval_minutes": 360, "startup_delay_seconds": 30, "concurrency": 4},
    "notifications": {
        "enabled": True, "notify_updates": True, "notify_errors": True,
        "notify_release_only": False, "max_individual": 5, "error_cooldown_hours": 24,
    },
    "github": {
        "api_url": "https://api.github.com", "token_env": "GITHUB_TOKEN",
        "cache_ttl_minutes": 60, "timeout_seconds": 20, "min_remaining": 5,
    },
    "registry": {
        "timeout_seconds": 20, "max_tag_pages": 10,
        "dockerhub_username_env": "DOCKERHUB_USERNAME", "dockerhub_token_env": "DOCKERHUB_TOKEN",
    },
    "update": {
        "pull_timeout_seconds": 900, "up_timeout_seconds": 300, "backup_timeout_seconds": 900,
        "health_timeout_seconds": 180, "settle_seconds": 15,
    },
}

ITEM_DEFAULTS = {
    "kind": "service", "category": "", "critical": False, "stateful": False, "update_policy": "manual",
    "github": None, "github_mode": "releases", "tag_regex": None, "max_pages": 3,
    "registry_tags": None, "verify": {"type": "health"}, "backup": {}, "containers": None,
    "version_probe": None, "max_major_step": None, "notes": "",
}


def load_env(path=None):
    p = Path(path or os.environ.get("ENV_FILE", BASE / ".env"))
    if not p.is_file():
        return
    if p.stat().st_mode & 0o077:
        print(f"WARNING: {p} is readable by other users; run: chmod 600 {p}", file=sys.stderr)
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        os.environ.setdefault(k.strip(), v)


def _merge(a, b):
    out = copy.deepcopy(a)
    for k, v in (b or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _expand(o):
    if isinstance(o, str):
        return os.path.expandvars(o)
    if isinstance(o, dict):
        return {k: _expand(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_expand(v) for v in o]
    return o


def load_config(path=None):
    p = Path(path or os.environ.get("TRACKER_CONFIG", BASE / "config.json"))
    user = json.loads(p.read_text()) if p.is_file() and p.stat().st_size else {}
    cfg = _expand(_merge(DEFAULTS, user))
    dr = os.environ.get("DRY_RUN")
    if dr is not None:
        cfg["dry_run"] = dr.strip().lower() not in ("0", "false", "no", "off")
    inv = Path(cfg["inventory_path"])
    cfg["inventory_path"] = str(inv if inv.is_absolute() else BASE / inv)
    cfg["allowed_user_ids"] = [int(x) for x in cfg["allowed_user_ids"]]
    if "${" in cfg["backup_dir"]:
        raise SystemExit("backup_dir references an unset environment variable (set GNODE_ROOT in .env)")
    return cfg


def load_inventory(path):
    data = json.loads(Path(path).read_text())
    items, seen = [], set()
    for raw in data["services"]:
        it = copy.deepcopy(ITEM_DEFAULTS)
        it.update(raw)
        it.setdefault("group", it["id"])
        if it["kind"] not in KINDS:
            raise SystemExit(f"inventory: {it['id']}: bad kind")
        for f in ("id", "group"):
            if not ID_RE.match(it[f]):
                raise SystemExit(f"inventory: bad {f} {it[f]!r} (use [a-z0-9-], max 24 chars)")
        if it["id"] in seen:
            raise SystemExit(f"inventory: duplicate id {it['id']}")
        if it["github"] and not GH_RE.match(it["github"]):
            raise SystemExit(f"inventory: {it['id']}: bad github repo {it['github']!r}")
        if it["kind"] != "custom" and not it.get("image"):
            raise SystemExit(f"inventory: {it['id']}: image required")
        seen.add(it["id"])
        items.append(it)
    return items
