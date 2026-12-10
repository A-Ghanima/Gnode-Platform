"""Docker/Compose access plus the guarded update engine.

Safety rules enforced here:
  * only fixed argv lists are executed (no shell, nothing from Telegram text reaches a command line)
  * only `compose pull|up -d --no-deps <one service>` ever mutates containers
  * no `down`, no volume/prune commands anywhere
  * dry_run (default) performs every read-only check but changes nothing
"""
import asyncio
import gzip
import json
import logging
import os
import re
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import aiohttp

import compose_edit
from compose_edit import EditError
from errors import Busy, DockerError  # noqa: F401
from logutil import ev
from registry import split_ref
from version_checker import UPDATE_AVAILABLE, version_pair
from versions import nums

log = logging.getLogger("docker")


async def run(argv, timeout=60, max_out=2_000_000):
    ev(log, "exec", argv=" ".join(argv[:7]))
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL)
    except FileNotFoundError:
        raise DockerError(f"{argv[0]} not found") from None
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise DockerError(f"timeout after {timeout}s: {' '.join(argv[:5])}") from None
    return proc.returncode, out[:max_out].decode(errors="replace"), err[:max_out].decode(errors="replace")


def parse_ts(s):
    if not s or s.startswith("0001"):
        return 0.0
    s = re.sub(r"(\.\d{1,6})\d*Z$", r"\1+00:00", s).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return 0.0


@dataclass
class ComposeCtx:
    project: str
    workdir: str
    files: list
    env_files: list
    service: str


class Docker:
    async def _d(self, *args, timeout=60):
        rc, out, err = await run(["docker", *args], timeout)
        if rc != 0:
            raise DockerError(f"docker {args[0]} failed: {err.strip()[:300]}")
        return out

    async def version(self):
        return (await self._d("version", "--format", "{{.Server.Version}}", timeout=10)).strip()

    @staticmethod
    def _ci(d):
        cfg, st = d.get("Config") or {}, d.get("State") or {}
        lab = cfg.get("Labels") or {}
        nets = (d.get("NetworkSettings") or {}).get("Networks") or {}
        split = lambda v: [x for x in (v or "").split(",") if x]
        return {
            "id": d["Id"], "name": d["Name"].lstrip("/"), "image_ref": cfg.get("Image", ""),
            "image_id": d.get("Image", ""), "state": st.get("Status"), "running": bool(st.get("Running")),
            "restarting": bool(st.get("Restarting")), "health": (st.get("Health") or {}).get("Status"),
            "started_at": st.get("StartedAt"), "restart_count": d.get("RestartCount", 0),
            "mounts": [{"type": m.get("Type"), "dest": m.get("Destination")} for m in d.get("Mounts") or []],
            "ips": [n["IPAddress"] for n in nets.values() if n.get("IPAddress")],
            "project": lab.get("com.docker.compose.project"), "service": lab.get("com.docker.compose.service"),
            "config_files": split(lab.get("com.docker.compose.project.config_files")),
            "workdir": lab.get("com.docker.compose.project.working_dir"),
            "env_files": split(lab.get("com.docker.compose.project.environment_file")),
        }

    async def containers(self):
        ids = (await self._d("ps", "-aq", "--no-trunc")).split()
        if not ids:
            return []
        return [self._ci(d) for d in json.loads(await self._d("inspect", *ids, timeout=60))]

    async def find(self, project, service):
        ids = (await self._d("ps", "-aq", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}",
                             "--filter", f"label=com.docker.compose.service={service}")).split()
        if not ids:
            return None
        return self._ci(json.loads(await self._d("inspect", ids[0]))[0])

    async def image_info(self, ref):
        rc, out, _ = await run(["docker", "image", "inspect", ref], 30)
        if rc != 0:
            return None
        d = json.loads(out)[0]
        return {"id": d["Id"], "repo_digests": d.get("RepoDigests") or [],
                "labels": (d.get("Config") or {}).get("Labels") or {}}

    async def pull(self, ref, timeout=900):
        await self._d("pull", ref, timeout=timeout)

    async def exec(self, name, argv, user=None, timeout=20):
        cmd = ["docker", "exec"] + (["-u", user] if user else []) + [name, *argv]
        rc, out, err = await run(cmd, timeout)
        return rc, out + err

    async def cp(self, name, path, dest, timeout=900):
        await self._d("cp", f"{name}:{path}", str(dest), timeout=timeout)

    async def dump(self, name, argv, path, timeout=900):
        proc = await asyncio.create_subprocess_exec(
            "docker", "exec", name, *argv, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL)

        async def pump():
            with gzip.open(path, "wb") as f:
                while True:
                    chunk = await proc.stdout.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
        err_t = asyncio.create_task(proc.stderr.read())
        try:
            await asyncio.wait_for(asyncio.gather(pump(), proc.wait()), timeout)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                proc.kill()
            raise DockerError("backup dump timed out") from None
        err = await err_t
        if proc.returncode != 0:
            raise DockerError(f"dump failed: {err.decode(errors='replace').strip()[:300]}")
        os.chmod(path, 0o600)
        if os.path.getsize(path) < 100:
            raise DockerError("dump file is empty")

    # --- compose ---
    @staticmethod
    def ctx_from(c):
        if not (c["project"] and c["service"] and c["config_files"] and c["workdir"]):
            raise DockerError("container was not created by Docker Compose (labels missing)")
        for f in c["config_files"] + c["env_files"]:
            if not os.path.isfile(f):
                raise DockerError(f"compose file not visible to the bot: {f} (mount GNODE_ROOT at the same path)")
        if not os.path.isdir(c["workdir"]):
            raise DockerError(f"project directory not visible to the bot: {c['workdir']}")
        return ComposeCtx(c["project"], c["workdir"], c["config_files"], c["env_files"], c["service"])

    async def compose(self, ctx, args, timeout=300):
        argv = ["docker", "compose", "--project-name", ctx.project, "--project-directory", ctx.workdir]
        for e in ctx.env_files:
            argv += ["--env-file", e]
        for f in ctx.files:
            argv += ["-f", f]
        rc, out, err = await run(argv + list(args), timeout)
        if rc != 0:
            raise DockerError(f"compose {args[0]} failed: {(err or out).strip()[-500:]}")
        return out

    async def compose_config(self, ctx):
        return json.loads(await self.compose(ctx, ["config", "--format", "json"], 60))


class OpLog:
    def __init__(self, db, op_id, title, dry, progress):
        self.db, self.op_id, self.title, self.dry, self.progress = db, op_id, title, dry, progress
        self.lines = []

    def render(self):
        head = f"Updating {self.title}" + ("  [DRY RUN]" if self.dry else "")
        return head + "\n\n" + "\n".join(self.lines[-14:])

    async def add(self, line):
        self.lines.append(line)
        self.db.op_log(self.op_id, line)
        ev(log, "update.step", op=self.op_id, msg=line)
        if self.progress:
            await self.progress(self.render())


class UpdateEngine:
    def __init__(self, cfg, inv, db, docker, checker):
        self.cfg, self.inv, self.db, self.docker, self.checker = cfg, inv, db, docker, checker
        self.u = cfg["update"]
        self.lock = asyncio.Lock()
        self.current = None

    @property
    def busy(self):
        return self.lock.locked()

    # ---------------- pre-flight ----------------
    async def preflight(self, unit_id):
        plan = {"unit_id": unit_id, "name": "", "vk": "", "members": [], "blockers": [], "warnings": [], "checks": []}
        unit = self.checker.unit(unit_id)
        if not unit:
            plan["blockers"].append("Unknown service.")
            return plan
        plan.update(name=unit["name"], vk=unit["vk"])
        members = [(it, r) for it, r in unit["items"] if r and r["status"] == UPDATE_AVAILABLE]
        if not members:
            plan["blockers"].append("No update is available for this service.")
            return plan
        try:
            ctrs = await self.docker.containers()
        except DockerError as e:
            plan["blockers"].append(f"Docker unreachable: {e}")
            return plan
        cache = {}
        for it, r in members:
            try:
                await self._plan_member(it, r, ctrs, plan, cache)
            except (DockerError, EditError) as e:
                plan["blockers"].append(f"{it['name']}: {e}")
        return plan

    async def _plan_member(self, it, r, ctrs, plan, cache):
        name = it["name"]
        if it.get("update_policy") == "never" or it["kind"] == "custom":
            plan["blockers"].append(f"{name}: update policy is 'never'.")
            return
        mode = "pull_only" if it["kind"] == "base_image" else ("pinned" if r.get("pinned") else "floating")
        m = {"item": it, "row": r, "mode": mode, "cur": r.get("installed_tag"), "target": r.get("target_tag"),
             "targets": []}
        if mode == "pull_only":
            plan["checks"].append(f"{name}: image pull only (images built FROM it must be rebuilt separately)")
            plan["members"].append(m)
            return
        mine = self.checker.match(it, ctrs)
        if not mine:
            plan["blockers"].append(f"{name}: container not found.")
            return
        seen = set()
        for c in mine:
            ctx = self.docker.ctx_from(c)  # raises if Compose config cannot be identified
            if (ctx.project, ctx.service) in seen:
                continue
            seen.add((ctx.project, ctx.service))
            ck = (ctx.project, tuple(ctx.files))
            if ck not in cache:
                cache[ck] = await self.docker.compose_config(ctx)
            svc = (cache[ck].get("services") or {}).get(ctx.service)
            if not svc:
                raise DockerError(f"service '{ctx.service}' not found in Compose config")
            if "build" in svc:
                raise DockerError(f"service '{ctx.service}' has a build: section (not a pulled image)")
            deps = svc.get("depends_on") or {}
            if isinstance(deps, list):
                deps = {d: {} for d in deps}
            for dn, spec in deps.items():
                dc = next((x for x in ctrs if x["project"] == ctx.project and x["service"] == dn), None)
                spec = spec or {}
                if not dc:
                    if spec.get("required", True):
                        plan["blockers"].append(f"{name}: dependency '{dn}' has no container.")
                elif not dc["running"]:
                    plan["blockers"].append(f"{name}: dependency '{dn}' is not running.")
                elif spec.get("condition") == "service_healthy" and dc["health"] != "healthy":
                    plan["blockers"].append(f"{name}: dependency '{dn}' is not healthy.")
            if it.get("stateful") and not any(x["type"] in ("volume", "bind") for x in c["mounts"]):
                plan["blockers"].append(f"{name}: stateful service without persistent volumes.")
            envf = (ctx.env_files[0] if ctx.env_files else os.path.join(ctx.workdir, ".env"))
            changes = []
            if mode == "pinned":
                step = it.get("max_major_step")
                if step and nums(m["target"])[0] - nums(m["cur"])[0] > step:
                    raise DockerError(f"major jump {m['cur']} -> {m['target']} exceeds the allowed step ({step})")
                changes = compose_edit.plan_edit(ctx.files, envf, ctx.service, m["cur"], m["target"])
            m["targets"].append({"container": c, "ctx": ctx, "changes": changes, "env_files": [envf] if os.path.isfile(envf) else [],
                                 "resolved": svc.get("image", "")})
            plan["checks"].append(f"{name}: Compose project '{ctx.project}', service '{ctx.service}'")
        if it.get("stateful") and not (it.get("backup") or {}):
            plan["warnings"].append(f"{name}: stateful service with no backup configured in inventory.json.")
        if it.get("notes"):
            plan["warnings"].append(f"{name}: {it['notes']}")
        if mode == "pinned":
            plan["checks"].append(f"{name}: Compose/.env tag will be changed {m['cur']} -> {m['target']} (backed up first)")
        else:
            plan["checks"].append(f"{name}: floating tag '{m['cur']}' (image digest comparison, no file edit)")
        plan["members"].append(m)

    # ---------------- execution ----------------
    async def execute(self, unit_id, vk, user_id=None, progress=None):
        if self.lock.locked():
            raise Busy("Another update is already running.")
        if self.checker.scan_lock.locked():
            raise Busy("A scan is running; try again in a moment.")
        async with self.lock:
            dry = bool(self.cfg["dry_run"])
            plan = await self.preflight(unit_id)
            unit = self.checker.unit(unit_id) or {"items": []}
            pairs = [(it["name"], version_pair(r)) for it, r in unit["items"] if r and r["status"] == UPDATE_AVAILABLE]
            from_v = "; ".join(f"{n}: {a}" for n, (a, b) in pairs)
            to_v = "; ".join(f"{n}: {b}" for n, (a, b) in pairs)
            op_id = self.db.op_start(unit_id, plan["name"] or unit_id, from_v, to_v, dry, user_id)
            olog = OpLog(self.db, op_id, plan["name"] or unit_id, dry, progress)
            self.current = {"op": op_id, "unit": unit_id, "since": time.time()}
            status, summary, recovery = "failed", "", None
            try:
                if plan["blockers"]:
                    status, summary = "blocked", "Not started: " + " ".join(plan["blockers"])
                elif vk != plan["vk"]:
                    status, summary = "aborted", "The available update changed after you confirmed. Nothing was done; review and confirm again."
                else:
                    status, summary, recovery = await self._run(plan, olog)
            except Exception as e:  # noqa: BLE001
                log.exception("update crashed")
                status, summary = "failed", f"Unexpected error: {type(e).__name__}: {e}"
            finally:
                self.current = None
            self.db.op_finish(op_id, status, summary)
            ev(log, "update.result", op=op_id, unit=unit_id, status=status)
            return {"op_id": op_id, "unit_id": unit_id, "name": plan["name"] or unit_id, "status": status,
                    "summary": summary, "recovery": recovery, "dry_run": dry, "from": from_v, "to": to_v,
                    "log": olog.lines}

    async def _run(self, plan, olog):
        done = []
        for m in plan["members"]:
            ok, status, msg, rec = await self._run_member(m, olog)
            if not ok:
                extra = f" Completed before the failure: {', '.join(done)}." if done else ""
                return status, f"{m['item']['name']}: {msg}.{extra}", rec
            done.append(m["item"]["name"])
        if self.cfg["dry_run"]:
            return "dry_run", "Dry run finished: nothing was changed.", None
        await self.checker.scan(units={plan["unit_id"]}, trigger="post-update")
        u = self.checker.unit(plan["unit_id"])
        note = " A rescan still reports an update (a newer version may have appeared)." if u and u["status"] == UPDATE_AVAILABLE else ""
        return "success", f"Updated and verified: {', '.join(done)}.{note}", None

    async def _run_member(self, m, olog):
        it, name, dry, u = m["item"], m["item"]["name"], bool(self.cfg["dry_run"]), self.u
        if m["mode"] == "pull_only":
            ref = it["image"]
            await olog.add(f"{name}: docker pull {ref}")
            if dry:
                await olog.add("[dry-run] nothing pulled")
                return True, "dry_run", "", None
            old = await self.docker.image_info(ref)
            try:
                await self.docker.pull(ref, u["pull_timeout_seconds"])
            except DockerError as e:
                return False, "failed", f"pull failed: {e}", None
            new = await self.docker.image_info(ref)
            if not new or (old and new["id"] == old["id"]):
                return False, "failed", "pull did not produce a new image", None
            await olog.add(f"✔ new image {new['id'][7:19]} (rebuild dependent images manually)")
            return True, "success", "", None

        bdir = Path(self.cfg["backup_dir"]) / f"{time.strftime('%Y%m%d-%H%M%S')}-{it['id']}"
        targets = m["targets"]
        await olog.add(f"{name}: backup")
        try:
            fb = await self._backup(it, m, bdir, olog, dry)
        except (DockerError, OSError) as e:
            return False, "failed", f"backup failed, nothing was changed: {e}", None

        changes = [c for t in targets for c in t["changes"]]
        uniq = {(c["path"], c["line"]): c for c in changes}.values()
        edited = []
        if m["mode"] == "pinned":
            for c in uniq:
                await olog.add(f"edit {os.path.basename(c['path'])}:{c['line'] + 1}  {c['old'].strip()}  ->  {c['new'].strip()}")
            if not dry:
                try:
                    edited = compose_edit.apply_changes(list(uniq))
                except EditError as e:
                    return False, "failed", f"cannot edit compose files: {e}", None

        async def undo():
            if edited:
                compose_edit.restore(fb)
                await olog.add("compose/.env restored from backup (no container was touched)")

        if dry:
            for t in targets:
                await olog.add(f"[dry-run] would run: docker compose -p {t['ctx'].project} pull {t['ctx'].service}")
                await olog.add(f"[dry-run] would run: docker compose -p {t['ctx'].project} up -d --no-deps {t['ctx'].service}")
            return True, "dry_run", "", None

        resolved = ""
        for t in targets:
            try:
                svc = (await self.docker.compose_config(t["ctx"]))["services"][t["ctx"].service]
            except (DockerError, KeyError) as e:
                await undo()
                return False, "failed", f"compose config invalid: {e}", None
            t["resolved"] = svc.get("image", "")
            resolved = resolved or t["resolved"]
            if m["mode"] == "pinned" and split_ref(t["resolved"])[2] != m["target"]:
                await undo()
                return False, "failed", f"compose resolves to {t['resolved']}, expected tag {m['target']}", None

        await olog.add(f"pull {resolved}")
        seen = set()
        for t in targets:
            if t["ctx"].service in seen:
                continue
            seen.add(t["ctx"].service)
            try:
                await self.docker.compose(t["ctx"], ["pull", t["ctx"].service], u["pull_timeout_seconds"])
            except DockerError as e:
                await undo()
                return False, "failed", f"pull failed, nothing was recreated: {e}", None
        new = await self.docker.image_info(resolved)
        if not new:
            await undo()
            return False, "failed", "image not present locally after pull", None
        if all(new["id"] == t["container"]["image_id"] for t in targets):
            await undo()
            return False, "failed", "pull produced no new image (registry digest unchanged?)", None
        await olog.add(f"✔ pulled image {new['id'][7:19]}")

        for t in targets:
            await olog.add(f"recreate {t['ctx'].service} (--no-deps)")
            try:
                await self.docker.compose(t["ctx"], ["up", "-d", "--no-deps", t["ctx"].service], u["up_timeout_seconds"])
            except DockerError as e:
                return False, "failed", f"recreate failed: {e}", self._recovery(m, bdir, fb)
        for t in targets:
            ok, why = await self._verify(it, t, new["id"], olog)
            if not ok:
                return False, "unhealthy", f"{t['ctx'].service}: {why}", self._recovery(m, bdir, fb)
        return True, "success", "", None

    async def _backup(self, it, m, bdir, olog, dry):
        spec = it.get("backup") or {}
        files, seen = [], set()
        for t in m["targets"]:
            for f in list(t["ctx"].files) + t["env_files"]:
                if f not in seen and os.path.isfile(f):
                    seen.add(f)
                    files.append(f)
        wants = [k for k in ("pre_exec", "dump", "cp") if spec.get(k)]
        if dry:
            await olog.add(f"[dry-run] would save {len(files)} compose/env file(s) + data ({', '.join(wants) or 'no data backup configured'}) to {bdir}")
            return []
        bdir.mkdir(parents=True, exist_ok=True)
        os.chmod(bdir, 0o700)
        fb = compose_edit.backup_files(files, bdir / "compose")
        await olog.add(f"✔ compose/env files saved to {bdir}/compose")
        c = m["targets"][0]["container"]
        if wants and not c["running"]:
            raise DockerError("container is not running; cannot back up its data")
        to = self.u["backup_timeout_seconds"]
        for argv in spec.get("pre_exec") or []:
            rc, out = await self.docker.exec(c["name"], argv, timeout=to)
            if rc != 0:
                raise DockerError(f"pre-backup command failed: {out.strip()[:200]}")
        if spec.get("dump") == "mariadb":
            sh = ('D=$(command -v mariadb-dump || command -v mysqldump) || exit 127; '
                  'exec "$D" -uroot -p"${MARIADB_ROOT_PASSWORD:-$MYSQL_ROOT_PASSWORD}" '
                  '--all-databases --single-transaction --routines --events')
            await self.docker.dump(c["name"], ["sh", "-c", sh], bdir / "mariadb-all.sql.gz", to)
            await olog.add("✔ MariaDB dump written")
        elif spec.get("dump") == "postgres":
            await self.docker.dump(c["name"], ["sh", "-c", 'exec pg_dumpall -U "${POSTGRES_USER:-postgres}"'],
                                   bdir / "postgres-all.sql.gz", to)
            await olog.add("✔ PostgreSQL dump written")
        for p in spec.get("cp") or []:
            dest = bdir / "data"
            dest.mkdir(exist_ok=True)
            await self.docker.cp(c["name"], p, dest, to)
            await olog.add(f"✔ copied {p}")
        return fb

    async def _verify(self, it, t, expect_id, olog):
        ctx = t["ctx"]
        spec = (it.get("verify_by_service") or {}).get(
            ctx.service, it.get("verify") or {"type": "health"}
        )
        total, settle = self.u["health_timeout_seconds"], self.u["settle_seconds"]
        deadline = time.time() + total
        last, rc0, c = "no container", None, None
        while time.time() < deadline:
            c = await self.docker.find(ctx.project, ctx.service)
            if not c:
                last = "container not found"
            elif c["image_id"] != expect_id:
                last = "container is not running the new image"
            elif c["restarting"] or c["state"] in ("restarting", "exited", "dead"):
                last = f"container state: {c['state']}"
            elif c["health"] == "healthy":
                break
            elif c["health"] in ("starting", "unhealthy"):
                last = f"health: {c['health']}"
            else:  # no healthcheck defined: running, no restarts, settled
                rc0 = c["restart_count"] if rc0 is None else rc0
                age = time.time() - parse_ts(c["started_at"])
                if c["restart_count"] > rc0:
                    last = "restart loop detected"
                elif age >= settle:
                    break
                else:
                    last = f"settling ({int(age)}s/{settle}s)"
            await asyncio.sleep(3)
        else:
            return False, f"not healthy within {total}s ({last})"
        typ = spec.get("type", "health")
        if typ == "exec":
            rc, out = await self.docker.exec(c["name"], spec["cmd"], timeout=20)
            if rc != 0 or (spec.get("expect") and spec["expect"] not in out):
                return False, f"application check failed: {out.strip()[:150]}"
        elif typ == "http":
            host = (c["ips"] or ["127.0.0.1"])[0]
            url = f"http://{host}:{spec['port']}{spec.get('path', '/')}"
            err = "no response"
            while True:
                try:
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
                        async with s.get(url, allow_redirects=False) as r:
                            if r.status < 500:
                                break
                            err = f"HTTP {r.status}"
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    err = type(e).__name__
                if time.time() > deadline:
                    return False, f"{url} did not respond OK ({err})"
                await asyncio.sleep(3)
        await olog.add(f"✔ {ctx.service} verified ({typ} check)")
        return True, ""

    @staticmethod
    def _recovery(m, bdir, fb):
        t = m["targets"][0]
        lines = [f"Backups: {bdir}"]
        if m["mode"] == "pinned" and fb:
            lines.append("Compose files were changed. To roll back, restore them:")
            lines += [f"  cp {bak} {orig}" for orig, bak in fb]
        lines += [f"Inspect: docker logs --tail 100 {t['container']['name']}",
                  f"Re-create after fixing/rolling back: cd {t['ctx'].workdir} && docker compose up -d --no-deps {t['ctx'].service}",
                  "Database/data backups were NOT restored automatically (live data may be newer). Restore manually only after checking the logs."]
        return "\n".join(lines)
