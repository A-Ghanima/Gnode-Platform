"""Version detection: running containers vs GitHub releases vs registry tags/digests. Ported from the legacy tracker.

Read-only with respect to Docker and the registries; it only writes its own results (`update_checks`). It implements
`UnitProvider` for the update engine and produces notification candidates for new updates.

Fixes carried over: C-8 (prereleases never offered; see versions.py), C-9 (registry credentials, see registry.py).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Protocol

from app.core.exceptions import DockerError
from app.core.redaction import ev, safe_exc
from app.infrastructure.database.db import Database
from app.infrastructure.docker import ContainerInfo, DockerClient
from app.services.update_manager.github import GitHubError
from app.services.update_manager.models import InventoryItem, ItemStatus, Unit
from app.services.update_manager.refs import canon, split_ref
from app.services.update_manager.registry import RegistryError
from app.services.update_manager.versions import (
    candidates,
    in_track,
    is_pinned,
    is_prerelease,
    key,
    newer_same_style,
    nums,
    strip_v,
    valid_tag,
)

log = logging.getLogger("checker")

UPDATE_AVAILABLE = "UPDATE_AVAILABLE"
RELEASE_AVAILABLE = "RELEASE_AVAILABLE"
UP_TO_DATE = "UP_TO_DATE"
UNAVAILABLE = "UNAVAILABLE"
ERROR = "ERROR"
UNTRACKED = "UNTRACKED"
PENDING = "PENDING"
RANK = [UPDATE_AVAILABLE, ERROR, RELEASE_AVAILABLE, UNAVAILABLE, UP_TO_DATE, UNTRACKED]
KEEP_CHECKS_PER_SERVICE = 5

Row = dict[str, Any]


class Registry(Protocol):
    async def manifest_digest(self, image: str, tag: str) -> str: ...
    async def tag_exists(self, image: str, tag: str) -> bool: ...
    async def list_tags(self, image: str) -> list[str]: ...


class GitHub(Protocol):
    async def latest_release(self, repo: str, mode: str = "releases", tag_regex: str | None = None, max_pages: int = 3) -> dict[str, Any]: ...


def short(d: str | None) -> str:
    d = d or ""
    return d[7:19] if d.startswith("sha256:") else d[:12]


def _digests(info: dict[str, Any] | None, host: str, repo: str) -> list[str]:
    out: list[str] = []
    for rd in (info or {}).get("repo_digests", []):
        name, _, dg = rd.partition("@")
        if canon(name) == f"{host}/{repo}":
            out.append(dg)
    return out


def _label_version(labels: dict[str, str] | None) -> str | None:
    v = (labels or {}).get("org.opencontainers.image.version")
    return v if v and re.search(r"\d", v) else None


class Checker:
    def __init__(self, db: Database, docker: DockerClient, inventory: list[InventoryItem], gh: GitHub, reg: Registry,
                 *, disabled: set[str] | None = None, concurrency: int = 4, clock: Any = time.time,
                 gnode_root: Path | str | None = None, self_container_name: str | None = None) -> None:
        self.db, self.docker, self.gh, self.reg = db, docker, gh, reg
        self.gnode_root = Path(gnode_root) if gnode_root else None
        self.self_container_name = self_container_name or os.environ.get("SELF_CONTAINER_NAME") or "gnode-ops"
        self.inv = inventory
        self.disabled = disabled or set()
        self.concurrency = concurrency
        self.clock = clock
        self.scan_lock = asyncio.Lock()
        self.docker_ok: bool | None = None
        self.docker_version: str | None = None
        self._rows: dict[str, Row] = {}
        self._dismissed: set[tuple[str, str]] = set()

    # ------------------------------------------------------------------ state
    def enabled_items(self) -> list[InventoryItem]:
        return [i for i in self.inv if i.id not in self.disabled]

    async def load(self) -> None:
        """Latest stored result per service and the dismissed set (called at start-up and after a scan)."""
        rows = await self.db.fetchall(
            "SELECT c.* FROM update_checks c JOIN (SELECT service_id, MAX(id) AS mid FROM update_checks GROUP BY service_id) m ON m.mid = c.id")
        self._rows = {r["service_id"]: {**json.loads(r["data"]), "item_id": r["service_id"], "status": r["status"], "checked_at": r["checked_at"]} for r in rows}
        self._dismissed = {(r["group_id"], r["version_key"]) for r in await self.db.fetchall("SELECT group_id, version_key FROM dismissed_updates")}

    async def dismiss(self, unit_id: str, vk: str, user_id: int) -> None:
        await self.db.execute("INSERT OR IGNORE INTO dismissed_updates(group_id, version_key, dismissed_at, dismissed_by) VALUES (?,?,?,?)",
                              (unit_id, vk, self.clock(), user_id))
        self._dismissed.add((unit_id, vk))

    # ------------------------------------------------------------------ matching (UnitProvider)
    def match(self, item: InventoryItem, containers: list[ContainerInfo]) -> list[ContainerInfo]:
        """Containers belonging to an inventory item. Explicit selectors win and are unambiguous: exact container
        names, "project/service" selectors, or the item's project+service pair. A bare service name never matches
        across projects. Without any selector we fall back to image matching, and the caller warns/blocks when that
        spans several Compose projects/services or divergent tags (see `_check` and the engine's plan)."""
        if item.kind == "base_image":
            return []
        if item.containers:
            names = {n for n in item.containers if "/" not in n}
            pairs = {(n.split("/", 1)[0], n.split("/", 1)[1]) for n in item.containers if "/" in n}
            return [c for c in containers if c.name in names or (c.project, c.service) in pairs]
        if item.project and item.service:
            return [c for c in containers if c.project == item.project and c.service == item.service]
        if item.kind == "custom":
            return []
        want = canon(item.image)
        return [c for c in containers if c.image_ref and canon(c.image_ref) == want]

    @staticmethod
    def _ambiguous(item: InventoryItem, mine: list[ContainerInfo]) -> list[tuple[str | None, str | None]]:
        """Distinct (project, service) groups matched without an explicit selector: possibly another project's
        same-image container swept in by image-only matching."""
        if item.containers or (item.project and item.service):
            return []
        groups = sorted({(c.project, c.service) for c in mine}, key=lambda g: (g[0] or "", g[1] or ""))
        return groups if len(groups) > 1 else []

    @staticmethod
    def _cview(c: ContainerInfo) -> dict[str, Any]:
        return {"name": c.name, "state": c.state, "health": c.health, "image_ref": c.image_ref, "image_id": short(c.image_id),
                "project": c.project, "service": c.service}

    # ------------------------------------------------------------------ scan
    async def scan(self, units: set[str] | None = None, trigger: str = "manual") -> dict[str, Any]:
        async with self.scan_lock:
            t0 = self.clock()
            ev(log, "scan.start", trigger=trigger, units=sorted(units) if units else "all")
            try:
                ctrs = await self.docker.containers()
                self.docker_version = await self.docker.version()
                self.docker_ok = True
            except DockerError:
                self.docker_ok = False
                raise
            items = [i for i in self.enabled_items() if units is None or i.group in units]
            sem = asyncio.Semaphore(self.concurrency)

            async def one(it: InventoryItem) -> Row:
                async with sem:
                    return await self.check_item(it, self.match(it, ctrs))

            rows = await asyncio.gather(*[one(i) for i in items])
            fails: dict[str, list[tuple[str, str]]] = {}
            for r in rows:
                await self._store(r)
                for src, msg in (r.get("failures") or {}).items():
                    fails.setdefault(src, []).append((r["name"], msg))
            await self.load()
            res = {"trigger": trigger, "count": len(rows), "duration": self.clock() - t0, "failures": fails,
                   "errors": sum(1 for r in rows if r["status"] == ERROR), "updates": sum(1 for r in rows if r["status"] == UPDATE_AVAILABLE)}
            ev(log, "scan.end", **{k: v for k, v in res.items() if k != "failures"}, failures=sum(map(len, fails.values())))
            return res

    async def _store(self, r: Row) -> None:
        data = {k: v for k, v in r.items() if k not in ("item_id", "status", "checked_at")}

        def fn(c: sqlite3.Connection) -> None:
            c.execute("INSERT INTO update_checks(service_id, group_id, status, installed, latest, detail, data, checked_at) VALUES (?,?,?,?,?,?,?,?)",
                      (r["item_id"], r["group"], r["status"], r.get("installed_tag"), r.get("latest_version") or r.get("target_tag"),
                       (r.get("detail") or "")[:500], json.dumps(data, default=str), r["checked_at"]))
            c.execute("DELETE FROM update_checks WHERE service_id=? AND id NOT IN "
                      "(SELECT id FROM update_checks WHERE service_id=? ORDER BY id DESC LIMIT ?)", (r["item_id"], r["item_id"], KEEP_CHECKS_PER_SERVICE))
        await self.db.tx(fn)

    async def check_item(self, it: InventoryItem, ctrs: list[ContainerInfo]) -> Row:
        row: Row = {"item_id": it.id, "group": it.group or it.id, "name": it.name, "kind": it.kind, "image": it.image, "status": UNAVAILABLE,
                    "detail": "", "error": None, "warnings": [], "failures": {}, "checked_at": self.clock(), "containers": [],
                    "installed_tag": None, "installed_version": None, "image_id": None, "running_digest": None, "latest_version": None,
                    "latest_tag": None, "target_tag": None, "registry_digest": None, "expected_digest": None, "release": None,
                    "update_key": None, "pinned": False}
        try:
            await self._check(it, ctrs, row)
        except DockerError as e:
            self._fail(row, "docker", e)
        except RegistryError as e:
            self._fail(row, "registry", e)
        except GitHubError as e:
            self._fail(row, "github", e)
        except Exception as e:
            ev(log, "check.crash", logging.ERROR, service=it.id, error=safe_exc(e))
            self._fail(row, "internal", safe_exc(e))
        ev(log, "version.compare", service=it.id, status=row["status"], installed=row["installed_tag"], latest=row["latest_version"] or row["target_tag"])
        return row

    @staticmethod
    def _fail(row: Row, src: str, e: object) -> None:
        msg = str(e)
        row.update(status=ERROR, error=msg, detail=f"Version detection failed ({src}): {msg}")
        row["failures"][src] = msg

    async def _check(self, it: InventoryItem, ctrs: list[ContainerInfo], row: Row) -> None:
        if it.kind == "custom":
            mine = self.match(it, ctrs)
            row["containers"] = [self._cview(c) for c in mine]
            row["status"] = UNTRACKED
            row["detail"] = "Detected. Custom container: tracked for presence only, never auto-updated." if mine else "Container not found."
            return
        if it.kind == "base_image":
            host, repo, tag, _ = split_ref(it.image)
            tag = tag or "latest"
            row["installed_tag"] = tag
            info = await self.docker.image_info(it.image)
            if not info:
                row["detail"] = "Image is not present locally."
                return
            row["image_id"] = short(info["id"])
            loc = _digests(info, host, repo)
            row["running_digest"] = loc[0] if loc else None
            row["mode"] = "pull_only"
            await self._floating(row, f"{host}/{repo}", tag, None, loc)
            return
        mine = self.match(it, ctrs)
        if not mine:
            row["detail"] = "No container found for this image."
            return
        row["containers"] = [self._cview(c) for c in mine]
        rep = mine[0]
        host, repo, tag, dg = split_ref(rep.image_ref)
        if not tag:
            if dg:
                row["detail"] = "Image is pinned by digest only; no tag to track."
                return
            tag = "latest"
        row["installed_tag"] = tag
        row["image_id"] = short(rep.image_id)
        info = await self.docker.image_info(rep.image_id)
        loc = _digests(info, host, repo)
        row["running_digest"] = loc[0] if loc else None
        if len({c.image_id for c in mine}) > 1:
            row["warnings"].append("Containers of this service run different image IDs.")
        tags = {split_ref(c.image_ref)[2] or "latest" for c in mine}
        if len(tags) > 1:
            row["warnings"].append(f"Containers of this service run divergent tags ({', '.join(sorted(tags))}); "
                                   "updates are blocked until they agree.")
        groups = self._ambiguous(it, mine)
        if groups:
            row["warnings"].append("Image-only matching spans several Compose projects/services ("
                                   + ", ".join(f"{p}/{sv}" for p, sv in groups)
                                   + "); set `containers` or `project`+`service` in the inventory to pin this down.")
        if any(c.name == self.self_container_name for c in mine):
            row["warnings"].append("This is the bot's own container; the update engine refuses to update it.")
        iv = await self._probe(it, rep) if (it.version_probe and rep.running) else None
        row["installed_version"] = iv or _label_version((info or {}).get("labels"))
        rel: dict[str, Any] | None = None
        if it.github:
            try:
                rel = await self.gh.latest_release(it.github, it.github_mode, it.tag_regex, it.max_pages)
                row["release"] = rel
                row["latest_version"] = rel["version"]
            except GitHubError as e:
                row["failures"]["github"] = str(e)
                row["warnings"].append(f"GitHub: {e}")
        imgref = f"{host}/{repo}"
        row["pinned"] = is_pinned(tag, it.registry_tags)
        if row["pinned"]:
            await self._pinned(it, row, imgref, tag, rel)
        else:
            await self._floating(row, imgref, tag, rel, loc)

    async def _probe(self, it: InventoryItem, rep: ContainerInfo) -> str | None:
        p = it.version_probe or {}
        try:
            rc, out = await self.docker.exec_check(rep.name, list(p["cmd"]), 15, user=p.get("user"))
        except DockerError:
            return None
        if rc != 0:
            return None
        try:
            m = re.search(p["regex"], out)
        except re.error:
            return None
        return m.group(1) if m and m.lastindex else None

    async def _pinned(self, it: InventoryItem, row: Row, imgref: str, tag: str, rel: dict[str, Any] | None) -> None:
        cur = key(tag)
        rt, target = it.registry_tags, None
        cur_pre = is_prerelease(tag)
        if rt:
            rx = re.compile(rt["regex"])
            # C-8 applies here too: prereleases are never offered to a final install, and no tag with characters
            # outside the Docker tag charset may reach a compose file.
            cand = [t for t in await self.reg.list_tags(imgref)
                    if valid_tag(t) and rx.search(t) and key(t) > cur and (cur_pre or not is_prerelease(t))]
            if rt.get("same_major"):
                cand = [t for t in cand if nums(t)[:1] == nums(tag)[:1]]
            target = max(cand, key=key) if cand else None
        else:
            if rel and key(rel["tag"]) > cur:
                for c in candidates(tag, rel["tag"]):
                    if valid_tag(c) and await self.reg.tag_exists(imgref, c):
                        target = c
                        break
            if not target:
                # Fall through to a registry search even when GitHub's newest release is <= installed: the image
                # may have been republished without a release (GitHub lag must not hide image-only updates).
                c2 = newer_same_style(await self.reg.list_tags(imgref), tag)
                target = max(c2, key=key) if c2 else None
        if target:
            row.update(status=UPDATE_AVAILABLE, target_tag=target, latest_tag=target, latest_version=strip_v(target), update_key=target,
                       detail=f"Newer image tag {target} exists in the registry.")
            try:
                # Resolve the expected digest now so the plan can bind it and the pull can be verified against it.
                row["expected_digest"] = row["registry_digest"] = await self.reg.manifest_digest(imgref, target)
            except RegistryError as e:
                row["warnings"].append(f"Could not resolve the digest of {imgref}:{target} ({e}); "
                                       "the update plan will not be digest-bound unless the engine resolves it.")
            if rel and key(rel["tag"]) > key(target):
                row["detail"] += f" GitHub already has {rel['version']} (image not published yet)."
        elif rel and key(rel["tag"]) > cur:
            row.update(status=RELEASE_AVAILABLE, update_key=f"release:{rel['version']}",
                       detail=f"GitHub release {rel['version']} exists but no matching Docker tag was found.")
        else:
            row.update(status=UP_TO_DATE, latest_tag=tag, detail="Running the latest matching tag.")

    async def _floating(self, row: Row, imgref: str, tag: str, rel: dict[str, Any] | None, loc: list[str]) -> None:
        remote = await self.reg.manifest_digest(imgref, tag)
        row["registry_digest"] = row["expected_digest"] = remote
        if not loc:
            row["detail"] = "Running image has no registry digest (built/loaded locally); cannot compare."
            return
        if remote not in loc:
            row.update(status=UPDATE_AVAILABLE, target_tag=tag, latest_tag=tag, update_key=f"{tag}@{short(remote)}",
                       detail=f"New image for floating tag '{tag}' (digest {short(loc[0])} -> {short(remote)}).")
            if rel and not in_track(tag, rel["version"]):
                row["detail"] += f" GitHub's newest release ({rel['version']}) is outside this tag's track; updating only pulls newer builds of '{tag}'."
            return
        row.update(status=UP_TO_DATE, latest_tag=tag, detail=f"Running image matches the registry digest for '{tag}'.")
        iv = row.get("installed_version")
        if rel and iv and nums(iv) and in_track(tag, rel["version"]) and key(rel["tag"]) > key(iv):
            row.update(status=RELEASE_AVAILABLE, update_key=f"release:{rel['version']}",
                       detail=f"GitHub release {rel['version']} is newer than the running {strip_v(iv)}, but tag '{tag}' has not been republished yet.")

    # ------------------------------------------------------------------ units (UnitProvider + UI views)
    def unit_views(self) -> list[dict[str, Any]]:
        us: dict[str, dict[str, Any]] = {}
        for it in self.enabled_items():
            gid = it.group or it.id
            u = us.setdefault(gid, {"id": gid, "name": it.group_name or it.name, "items": []})
            u["items"].append((it, self._rows.get(it.id)))
        for u in us.values():
            rs = [r for _, r in u["items"] if r]
            sts = [r["status"] for r in rs]
            u["status"] = next((s for s in RANK if s in sts), PENDING)
            pick = [r for r in rs if r["status"] == UPDATE_AVAILABLE] or [r for r in rs if r["status"] == RELEASE_AVAILABLE]
            u["vk"] = hashlib.sha1("|".join(sorted(f"{r['item_id']}:{r['update_key']}" for r in pick)).encode(), usedforsecurity=False).hexdigest()[:8] if pick else ""
            u["dismissed"] = (u["id"], u["vk"]) in self._dismissed
            u["critical"] = any(it.critical for it, _ in u["items"])
            u["checked_at"] = max((r["checked_at"] for r in rs), default=None)
        return list(us.values())

    def _to_unit(self, v: dict[str, Any]) -> Unit:
        def st(r: Row | None) -> ItemStatus | None:
            return None if not r else ItemStatus(r["status"], r.get("installed_tag"), r.get("target_tag"), bool(r.get("pinned")),
                                                 r.get("installed_version"), r.get("latest_version"),
                                                 r.get("expected_digest") or r.get("registry_digest"))
        return Unit(v["id"], v["name"], v["vk"], tuple((it, st(r)) for it, r in v["items"]))

    def unit(self, unit_id: str) -> Unit | None:
        v = next((x for x in self.unit_views() if x["id"] == unit_id), None)
        return self._to_unit(v) if v else None

    def candidates(self) -> list[Unit]:
        return [self._to_unit(v) for v in self.unit_views() if v["status"] == UPDATE_AVAILABLE]

    async def rescan(self, unit_ids: set[str], trigger: str) -> None:
        await self.scan(unit_ids, trigger)

    # ------------------------------------------------------------------ notification candidates
    def new_update_notices(self) -> list[dict[str, Any]]:
        """Units with an update that nobody dismissed. The notifier decides whether this version key was already announced."""
        return [v for v in self.unit_views() if v["status"] == UPDATE_AVAILABLE and v["vk"] and not v["dismissed"]]

    # ------------------------------------------------------------------ inventory validation
    async def validate(self) -> list[tuple[str, str, str]]:
        out: list[tuple[str, str, str]] = []
        ctrs = await self.docker.containers()
        for it in self.enabled_items():
            mine = self.match(it, ctrs)
            if it.kind == "custom":
                out.append(("ok" if mine else "warn", it.name, "container detected" if mine else "container not found"))
                continue
            msgs: list[str] = []
            level = "ok"
            if any(c.name == self.self_container_name for c in mine):
                level = "warn"
                msgs.append("this is the bot's own container (self-update is refused)")
            if self.gnode_root is not None:
                root = os.path.realpath(self.gnode_root)
                outside = sorted({p for c in mine for p in (*c.config_files, *c.env_files, c.workdir or "")
                                  if p and os.path.commonpath([root, os.path.realpath(p)]) != root})
                if outside:
                    level = "fail"
                    msgs.append(f"compose paths outside GNODE_ROOT: {', '.join(outside)}")
            if it.kind == "service" and not mine:
                level = "warn"
                msgs.append("no container uses this image")
            if it.github:
                try:
                    rel = await self.gh.latest_release(it.github, it.github_mode, it.tag_regex, it.max_pages)
                    msgs.append(f"GitHub {it.github} -> {rel['tag']}")
                except GitHubError as e:
                    level = "fail"
                    msgs.append(f"GitHub {it.github}: {e}")
            try:
                _, _, tag, _ = split_ref(mine[0].image_ref if mine else it.image)
                tag = tag or "latest"
                await self.reg.manifest_digest(it.image, tag)
                msgs.append(f"registry OK ({tag})")
            except RegistryError as e:
                level = "fail"
                msgs.append(f"registry: {e}")
            out.append((level, it.name, "; ".join(msgs)))
        return out


