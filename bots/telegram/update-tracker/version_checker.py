"""Version detection: running containers vs GitHub releases vs registry tags/digests."""
import asyncio
import hashlib
import logging
import re
import time

from errors import DockerError
from github import GitHubError
from logutil import ev
from registry import RegistryError, canon, split_ref
from versions import candidates, in_track, is_pinned, key, newer_same_style, nums, split_tag, strip_v

log = logging.getLogger("checker")

UPDATE_AVAILABLE = "UPDATE_AVAILABLE"
RELEASE_AVAILABLE = "RELEASE_AVAILABLE"
UP_TO_DATE = "UP_TO_DATE"
UNAVAILABLE = "UNAVAILABLE"
ERROR = "ERROR"
UNTRACKED = "UNTRACKED"
PENDING = "PENDING"
RANK = [UPDATE_AVAILABLE, ERROR, RELEASE_AVAILABLE, UNAVAILABLE, UP_TO_DATE, UNTRACKED]
LABELS = {UPDATE_AVAILABLE: "Update available", RELEASE_AVAILABLE: "GitHub release available (no Docker image yet)",
          UP_TO_DATE: "Up to date", UNAVAILABLE: "Update unavailable", ERROR: "Version detection failed",
          UNTRACKED: "Detected, not tracked", PENDING: "Not scanned yet"}


def short(d):
    return (d or "")[7:19] if (d or "").startswith("sha256:") else (d or "")[:12]


def version_pair(row):
    """(installed, latest) display strings for a service row."""
    tag, iv = row.get("installed_tag"), row.get("installed_version")
    if iv:
        inst = strip_v(iv)
        if tag and not split_tag(tag):
            inst += f" (tag {tag})"
    elif tag and not split_tag(tag):
        inst = f"{tag} (version unknown)"
    else:
        inst = strip_v(tag or "?")
    if row["status"] == UPDATE_AVAILABLE and row.get("pinned"):
        lat = strip_v(row.get("target_tag") or "?")
    elif row["status"] == UPDATE_AVAILABLE:
        lv = row.get("latest_version")
        if lv and not in_track(row.get("target_tag"), lv):
            lv = None  # GitHub's newest release is outside the track this tag follows
        lat = (strip_v(lv) + " " if lv else "") + f"(new image for tag {row.get('target_tag')})"
    else:
        lat = strip_v(row.get("latest_version") or row.get("latest_tag") or "?")
    return inst, lat


def _digests(info, host, repo):
    out = []
    for rd in (info or {}).get("repo_digests", []):
        name, _, dg = rd.partition("@")
        if canon(name) == f"{host}/{repo}":
            out.append(dg)
    return out


def _label_version(labels):
    v = (labels or {}).get("org.opencontainers.image.version")
    return v if v and re.search(r"\d", v) else None


class Checker:
    def __init__(self, cfg, inv, db, docker, gh, reg):
        self.cfg, self.inv, self.db, self.docker, self.gh, self.reg = cfg, inv, db, docker, gh, reg
        self.scan_lock = asyncio.Lock()
        self.docker_ok = None
        self.docker_version = None

    # ---------- helpers ----------
    def enabled_items(self):
        return [i for i in self.inv if i["id"] not in self.cfg["disabled_services"]]

    @staticmethod
    def match(it, ctrs):
        if it["kind"] == "base_image":
            return []
        if it.get("containers"):
            names = set(it["containers"])
            return [c for c in ctrs if c["name"] in names or c["service"] in names]
        if it["kind"] == "custom":
            return []
        want = canon(it["image"])
        return [c for c in ctrs if c["image_ref"] and canon(c["image_ref"]) == want]

    @staticmethod
    def _cview(c):
        return {"name": c["name"], "state": c["state"], "health": c["health"], "image_ref": c["image_ref"],
                "image_id": short(c["image_id"]), "project": c["project"], "service": c["service"]}

    # ---------- scan ----------
    async def scan(self, units=None, trigger="manual"):
        async with self.scan_lock:
            t0 = time.time()
            ev(log, "scan.start", trigger=trigger, units=sorted(units) if units else "all")
            try:
                ctrs = await self.docker.containers()
                self.docker_version = await self.docker.version()
                self.docker_ok = True
            except DockerError:
                self.docker_ok = False
                raise
            items = [i for i in self.enabled_items() if units is None or i["group"] in units]
            sem = asyncio.Semaphore(self.cfg["scan"]["concurrency"])

            async def one(it):
                async with sem:
                    return await self.check_item(it, self.match(it, ctrs))
            rows = await asyncio.gather(*[one(i) for i in items])
            fails = {}
            for r in rows:
                self.db.upsert_service(r)
                for src, msg in (r.get("failures") or {}).items():
                    fails.setdefault(src, []).append((r["name"], msg))
            dur = time.time() - t0
            res = {"trigger": trigger, "count": len(rows), "duration": dur, "failures": fails,
                   "errors": sum(1 for r in rows if r["status"] == ERROR),
                   "updates": sum(1 for r in rows if r["status"] == UPDATE_AVAILABLE)}
            if units is None:
                self.db.set_setting("last_scan_ts", time.time())
                self.db.set_setting("last_scan_duration", round(dur, 1))
                self.db.set_setting("last_scan_trigger", trigger)
                self.db.set_setting("last_scan_summary", f"{res['count']} services, {res['updates']} updates, {res['errors']} errors")
            ev(log, "scan.end", **{k: v for k, v in res.items() if k != "failures"}, failures=sum(map(len, fails.values())))
            return res

    async def check_item(self, it, ctrs):
        row = {"item_id": it["id"], "group": it["group"], "name": it["name"], "kind": it["kind"],
               "image": it.get("image"), "status": UNAVAILABLE, "detail": "", "error": None, "warnings": [],
               "failures": {}, "checked_at": time.time(), "containers": [], "installed_tag": None,
               "installed_version": None, "image_id": None, "running_digest": None, "latest_version": None,
               "latest_tag": None, "target_tag": None, "registry_digest": None, "release": None,
               "update_key": None, "pinned": False}
        try:
            await self._check(it, ctrs, row)
        except DockerError as e:
            self._fail(row, "docker", e)
        except RegistryError as e:
            self._fail(row, "registry", e)
        except GitHubError as e:
            self._fail(row, "github", e)
        except Exception as e:  # noqa: BLE001
            log.exception("check failed for %s", it["id"])
            self._fail(row, "internal", f"{type(e).__name__}: {e}")
        ev(log, "version.compare", service=it["id"], status=row["status"], installed=row["installed_tag"],
           latest=row["latest_version"] or row["target_tag"])
        return row

    @staticmethod
    def _fail(row, src, e):
        row.update(status=ERROR, error=str(e), detail=f"Version detection failed ({src}): {e}")
        row["failures"][src] = str(e)

    async def _check(self, it, ctrs, row):
        kind = it["kind"]
        if kind == "custom":
            mine = self.match(it, ctrs)
            row["containers"] = [self._cview(c) for c in mine]
            row["status"] = UNTRACKED
            row["detail"] = "Detected. Custom container: tracked for presence only, never auto-updated." if mine else "Container not found."
            return
        if kind == "base_image":
            host, repo, tag, _ = split_ref(it["image"])
            tag = tag or "latest"
            row["installed_tag"] = tag
            info = await self.docker.image_info(it["image"])
            if not info:
                row["detail"] = "Image is not present locally."
                return
            row["image_id"] = short(info["id"])
            loc = _digests(info, host, repo)
            row["running_digest"] = loc[0] if loc else None
            row["mode"] = "pull_only"
            await self._floating(it, row, f"{host}/{repo}", tag, None, loc)
            return
        mine = self.match(it, ctrs)
        if not mine:
            row["detail"] = "No container found for this image."
            return
        row["containers"] = [self._cview(c) for c in mine]
        rep = mine[0]
        host, repo, tag, dg = split_ref(rep["image_ref"])
        if not tag:
            if dg:
                row["detail"] = "Image is pinned by digest only; no tag to track."
                return
            tag = "latest"
        row["installed_tag"] = tag
        row["image_id"] = short(rep["image_id"])
        info = await self.docker.image_info(rep["image_id"])
        loc = _digests(info, host, repo)
        row["running_digest"] = loc[0] if loc else None
        if len({c["image_id"] for c in mine}) > 1:
            row["warnings"].append("Containers of this service run different image IDs.")
        iv = await self._probe(it, rep) if (it.get("version_probe") and rep["running"]) else None
        row["installed_version"] = iv or _label_version((info or {}).get("labels"))
        rel = None
        if it.get("github"):
            try:
                rel = await self.gh.latest_release(it["github"], it["github_mode"], it["tag_regex"], it["max_pages"])
                row["release"] = rel
                row["latest_version"] = rel["version"]
            except GitHubError as e:
                row["failures"]["github"] = str(e)
                row["warnings"].append(f"GitHub: {e}")
        imgref = f"{host}/{repo}"
        row["pinned"] = is_pinned(tag, it.get("registry_tags"))
        if row["pinned"]:
            await self._pinned(it, row, imgref, tag, rel)
        else:
            await self._floating(it, row, imgref, tag, rel, loc)

    async def _probe(self, it, rep):
        p = it["version_probe"]
        try:
            rc, out = await self.docker.exec(rep["name"], p["cmd"], user=p.get("user"), timeout=15)
        except DockerError:
            return None
        m = re.search(p["regex"], out) if rc == 0 else None
        return m.group(1) if m else None

    async def _pinned(self, it, row, imgref, tag, rel):
        cur = key(tag)
        rt, target = it.get("registry_tags"), None
        if rt:
            rx = re.compile(rt["regex"])
            cand = [t for t in await self.reg.list_tags(imgref) if rx.search(t) and key(t) > cur]
            if rt.get("same_major"):
                cand = [t for t in cand if nums(t)[:1] == nums(tag)[:1]]
            target = max(cand, key=key) if cand else None
        elif rel is None or key(rel["tag"]) > cur:
            if rel:
                for c in candidates(tag, rel["tag"]):
                    if await self.reg.tag_exists(imgref, c):
                        target = c
                        break
            if not target:
                c2 = newer_same_style(await self.reg.list_tags(imgref), tag)
                target = max(c2, key=key) if c2 else None
        if target:
            row.update(status=UPDATE_AVAILABLE, target_tag=target, latest_tag=target,
                       latest_version=strip_v(target), update_key=target,
                       detail=f"Newer image tag {target} exists in the registry.")
            if rel and key(rel["tag"]) > key(target):
                row["detail"] += f" GitHub already has {rel['version']} (image not published yet)."
        elif rel and key(rel["tag"]) > cur:
            row.update(status=RELEASE_AVAILABLE, update_key=f"release:{rel['version']}",
                       detail=f"GitHub release {rel['version']} exists but no matching Docker tag was found.")
        else:
            row.update(status=UP_TO_DATE, latest_tag=tag, detail="Running the latest matching tag.")

    async def _floating(self, it, row, imgref, tag, rel, loc):
        remote = await self.reg.manifest_digest(imgref, tag)
        row["registry_digest"] = remote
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
                       detail=f"GitHub release {rel['version']} is newer than the running {strip_v(iv)}, "
                              f"but tag '{tag}' has not been republished yet.")

    # ---------- units (one card per upstream group) ----------
    def units(self):
        rows = {r["item_id"]: r for r in self.db.services()}
        dis = self.db.dismissed_set()
        us = {}
        for it in self.enabled_items():
            u = us.setdefault(it["group"], {"id": it["group"], "name": it.get("group_name") or it["name"], "items": []})
            u["items"].append((it, rows.get(it["id"])))
        for u in us.values():
            rs = [r for _, r in u["items"] if r]
            sts = [r["status"] for r in rs]
            u["status"] = next((s for s in RANK if s in sts), PENDING)
            pick = [r for r in rs if r["status"] == UPDATE_AVAILABLE] or [r for r in rs if r["status"] == RELEASE_AVAILABLE]
            u["vk"] = hashlib.sha1("|".join(sorted(f"{r['item_id']}:{r['update_key']}" for r in pick)).encode()).hexdigest()[:8] if pick else ""
            u["dismissed"] = (u["id"], u["vk"]) in dis
            u["critical"] = any(it["critical"] for it, _ in u["items"])
            u["checked_at"] = max((r["checked_at"] for r in rs), default=None)
        return list(us.values())

    def unit(self, gid):
        return next((u for u in self.units() if u["id"] == gid), None)

    # ---------- validation of the inventory ----------
    async def validate(self):
        out = []
        ctrs = await self.docker.containers()
        for it in self.enabled_items():
            mine = self.match(it, ctrs)
            msgs, level = [], "ok"
            if it["kind"] == "custom":
                out.append(("ok" if mine else "warn", it["name"], "container detected" if mine else "container not found"))
                continue
            if it["kind"] == "service" and not mine:
                level = "warn"
                msgs.append("no container uses this image")
            if it.get("github"):
                try:
                    rel = await self.gh.latest_release(it["github"], it["github_mode"], it["tag_regex"], it["max_pages"])
                    msgs.append(f"GitHub {it['github']} -> {rel['tag']}")
                except GitHubError as e:
                    level = "fail"
                    msgs.append(f"GitHub {it['github']}: {e}")
            try:
                _, _, tag, _ = split_ref(mine[0]["image_ref"] if mine else it["image"])
                tag = tag or "latest"
                await self.reg.manifest_digest(it["image"], tag)
                msgs.append(f"registry OK ({tag})")
            except RegistryError as e:
                level = "fail"
                msgs.append(f"registry: {e}")
            out.append((level, it["name"], "; ".join(msgs)))
        return out
