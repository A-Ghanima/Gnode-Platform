"""inventory.json loader. Strict: a typo in an admin-edited file fails at start-up with a precise message instead of
silently disabling a safety check. The legacy `backup` section (cp / dump / pre_exec shell fragments) is NOT executed any more:
pre-update backups go through the Backup Engine via `backup_target`."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from app.core.exceptions import ConfigError
from app.services.update_manager.models import InventoryItem

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")
# owner: GitHub login rules (no dots/underscores, no leading/trailing hyphen); repo: no ".." path traversal, ever.
GH_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
GITHUB_MODES = {"releases", "tags"}
MAX_PAGES_LIMIT = 20
BACKUP_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
KINDS = {"service", "base_image", "custom"}
POLICIES = {"manual", "never"}
VERIFY_TYPES = {"health", "exec", "http"}
CONTAINER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
KNOWN = {"id", "name", "image", "kind", "critical", "stateful", "update_policy", "backup_target", "backup_exempt", "verify",
         "verify_by_service", "max_major_step", "notes", "group", "group_name", "category", "github", "github_mode", "tag_regex",
         "max_pages", "registry_tags", "version_probe", "containers", "backup", "project", "service"}


def _fail(item: str, msg: str) -> ConfigError:
    return ConfigError(f"inventory: {item}: {msg}")


def _bool(item: str, raw: dict[str, Any], field: str, default: bool = False) -> bool:
    """Strict boolean: the string "false" is truthy in Python and must never silently enable a safety-relevant flag."""
    v = raw.get(field, default)
    if not isinstance(v, bool):
        raise _fail(item, f"{field} must be true or false (got {v!r})")
    return v


def _check_verify(item: str, v: Any) -> dict[str, Any]:
    if not isinstance(v, dict) or v.get("type", "health") not in VERIFY_TYPES:
        raise _fail(item, f"verify.type must be one of {sorted(VERIFY_TYPES)}")
    t = v.get("type", "health")
    if t == "exec":
        if not (isinstance(v.get("cmd"), list) and v["cmd"]
                and all(isinstance(x, str) and x and "\x00" not in x for x in v["cmd"])):
            raise _fail(item, "verify.cmd must be a non-empty list of strings")
        if "expect" in v and not isinstance(v["expect"], str):
            raise _fail(item, "verify.expect must be a string")
    if t == "http":
        port = v.get("port")
        if not (isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536):
            raise _fail(item, "verify.port must be a port number")
        path = v.get("path", "/")
        # The engine builds http://<container-ip>:<port><path>. A path not starting with "/" (e.g. "@evil.example/")
        # would turn the container address into URL userinfo and probe an attacker-chosen host instead.
        if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
                or any(ch.isspace() or ord(ch) < 0x20 for ch in path) or "\\" in path):
            raise _fail(item, "verify.path must be an absolute URL path starting with a single '/'")
        exp = v.get("expected_status")
        if exp is not None:
            codes = exp if isinstance(exp, list) else [exp]
            if not codes or not all(isinstance(c, int) and not isinstance(c, bool) and 100 <= c <= 599 for c in codes):
                raise _fail(item, "verify.expected_status must be an HTTP status code or a list of them")
    return v


def parse_inventory(data: dict[str, Any]) -> tuple[list[InventoryItem], list[str]]:
    """Return (items, warnings)."""
    if not isinstance(data, dict) or not isinstance(data.get("services"), list):
        raise ConfigError("inventory: top level must be an object with a 'services' list")
    items: list[InventoryItem] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for raw in data["services"]:
        if not isinstance(raw, dict) or "id" not in raw:
            raise ConfigError("inventory: every service needs an 'id'")
        iid = str(raw["id"])
        if not ID_RE.match(iid):
            raise _fail(iid, "bad id (use [a-z0-9-], max 24 chars)")
        if iid in seen:
            raise _fail(iid, "duplicate id")
        seen.add(iid)
        unknown = set(raw) - KNOWN
        if unknown:
            raise _fail(iid, f"unknown field(s) {sorted(unknown)}")
        kind = raw.get("kind", "service")
        if kind not in KINDS:
            raise _fail(iid, f"bad kind {kind!r}")
        if kind != "custom" and not raw.get("image"):
            raise _fail(iid, "image is required")
        policy = raw.get("update_policy", "manual")
        if policy not in POLICIES:
            raise _fail(iid, f"update_policy must be one of {sorted(POLICIES)}")
        group = str(raw.get("group", iid))
        if not ID_RE.match(group):
            raise _fail(iid, f"bad group {group!r}")
        gh = raw.get("github")
        if gh is not None and (not isinstance(gh, str) or not GH_RE.match(gh) or ".." in gh):
            raise _fail(iid, f"bad github repo {gh!r}")
        gh_mode = raw.get("github_mode", "releases")
        if gh_mode not in GITHUB_MODES:
            raise _fail(iid, f"github_mode must be one of {sorted(GITHUB_MODES)}")
        max_pages = raw.get("max_pages", 3)
        if not (isinstance(max_pages, int) and not isinstance(max_pages, bool) and 1 <= max_pages <= MAX_PAGES_LIMIT):
            raise _fail(iid, f"max_pages must be an integer between 1 and {MAX_PAGES_LIMIT}")
        backup_target = raw.get("backup_target")
        if backup_target is not None and not (isinstance(backup_target, str) and BACKUP_TARGET_RE.match(backup_target)):
            raise _fail(iid, "backup_target must be a backup target id (string)")
        for f in ("tag_regex",):
            if raw.get(f) is not None:
                if not isinstance(raw[f], str):
                    raise _fail(iid, f"{f} must be a string")
                try:
                    re.compile(raw[f])
                except re.error as e:
                    raise _fail(iid, f"{f} is not a valid regex: {e}") from e
        rt = raw.get("registry_tags")
        if rt is not None:
            if not isinstance(rt, dict) or not isinstance(rt.get("regex"), str) or not rt["regex"]:
                raise _fail(iid, "registry_tags needs a 'regex'")
            if "same_major" in rt and not isinstance(rt["same_major"], bool):
                raise _fail(iid, "registry_tags.same_major must be true or false")
            try:
                re.compile(rt["regex"])
            except re.error as e:
                raise _fail(iid, f"registry_tags.regex invalid: {e}") from e
        probe = raw.get("version_probe")
        if probe is not None:
            if not (isinstance(probe, dict) and isinstance(probe.get("cmd"), list) and probe["cmd"]
                    and all(isinstance(x, str) and x and "\x00" not in x for x in probe["cmd"])
                    and isinstance(probe.get("regex"), str) and probe["regex"]):
                raise _fail(iid, "version_probe needs 'cmd' (non-empty list of strings) and 'regex'")
            try:
                compiled = re.compile(probe["regex"])
            except re.error as e:
                raise _fail(iid, f"version_probe.regex invalid: {e}") from e
            if compiled.groups < 1:
                raise _fail(iid, "version_probe.regex needs one capture group for the version")
            if probe.get("user") is not None and not (isinstance(probe["user"], str) and CONTAINER_RE.match(probe["user"])):
                raise _fail(iid, "version_probe.user must be a valid user name")
        names = raw.get("containers") or []
        def _selector(n: Any) -> bool:
            if not isinstance(n, str):
                return False
            parts = n.split("/")
            return all(CONTAINER_RE.match(x) for x in parts) and len(parts) in (1, 2)
        if not (isinstance(names, list) and all(_selector(n) for n in names)):
            raise _fail(iid, "containers must be a list of exact container names or 'project/service' selectors")
        project, service = raw.get("project"), raw.get("service")
        for label, val in (("project", project), ("service", service)):
            if val is not None and not (isinstance(val, str) and CONTAINER_RE.match(val)):
                raise _fail(iid, f"{label} must be a valid Compose {label} name")
        if bool(project) != bool(service):
            raise _fail(iid, "project and service must be given together")
        verify = _check_verify(iid, raw["verify"] if raw.get("verify") is not None else {"type": "health"})
        vbs_raw = raw.get("verify_by_service") or {}
        if not isinstance(vbs_raw, dict) or not all(isinstance(k, str) and CONTAINER_RE.match(k) for k in vbs_raw):
            raise _fail(iid, "verify_by_service must map Compose service names to verify specs")
        vbs = {k: _check_verify(iid, v) for k, v in vbs_raw.items()}
        mms = raw.get("max_major_step")
        if mms is not None and not (isinstance(mms, int) and not isinstance(mms, bool) and mms >= 1):
            raise _fail(iid, "max_major_step must be a positive integer")
        if raw.get("backup") and not raw.get("backup_target") and not raw.get("backup_exempt"):
            warnings.append(f"{iid}: legacy `backup` section is ignored; define a backup target and set `backup_target` "
                            f"(updates of this stateful service stay blocked until then)")
        for f in ("name", "image", "notes", "group_name", "category"):
            if raw.get(f) is not None and not isinstance(raw[f], str):
                raise _fail(iid, f"{f} must be a string")
        items.append(InventoryItem(
            id=iid, name=str(raw.get("name", iid)), image=str(raw.get("image", "")), kind=kind,
            critical=_bool(iid, raw, "critical"), stateful=_bool(iid, raw, "stateful"), update_policy=policy,
            backup_target=backup_target, backup_exempt=_bool(iid, raw, "backup_exempt"), verify=verify,
            verify_by_service=vbs, max_major_step=mms, notes=str(raw.get("notes", "")), group=group,
            group_name=str(raw.get("group_name", "")), category=str(raw.get("category", "")),
            github=gh, github_mode=gh_mode, tag_regex=raw.get("tag_regex"), max_pages=max_pages,
            registry_tags=rt, version_probe=probe, containers=tuple(names), project=project, service=service))
    return items, warnings


def load_inventory(path: Path) -> tuple[list[InventoryItem], list[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"inventory: cannot read {path}: {type(e).__name__}") from e
    return parse_inventory(data)
