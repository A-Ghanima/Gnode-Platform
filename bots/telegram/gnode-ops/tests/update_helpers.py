"""In-memory stand-ins for Docker, the version checker and the backup engine, used by the update engine tests."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from app.core.exceptions import DockerError
from app.core.permissions import Actor
from app.infrastructure.docker import ComposeCtx, ContainerInfo, DockerClient
from app.services.backup_manager.models import JobResult, TargetResult
from app.services.update_manager import compose_edit
from app.services.update_manager.models import InventoryItem, ItemStatus, Unit
from app.services.update_manager.refs import canon

OLD = "2020-01-01T00:00:00Z"


def img_id(n: str) -> str:
    return "sha256:" + (n * 64)[:64]


class FakeDockerClient(DockerClient):
    def __init__(self) -> None:
        super().__init__(binary="/nonexistent/docker")
        self.ctrs: dict[str, ContainerInfo] = {}
        self.local: dict[str, str] = {}            # image ref or id -> id
        self.registry: dict[str, str] = {}         # ref -> id that a pull will fetch
        self.calls: list[tuple[str, ...]] = []
        self.fail: dict[str, Exception] = {}
        self.unhealthy_after_up: set[str] = set()
        self.config_overrides: dict[tuple[str, str], str] = {}
        self.fail_get: dict[str, Exception] = {}
        self.action_noop = False
        self.log_text = ""
        self.repo_digests: dict[str, list[str]] = {}      # image ref or id -> repo digests reported by `image inspect`

    def add(self, name: str, project: str, service: str, ref: str, image: str, files: list[str], workdir: str, **kw: Any) -> None:
        self.ctrs[name] = ContainerInfo(
            id=name, name=name, image_ref=ref, image_id=image, state="running", running=True, restarting=False, health=kw.pop("health", "healthy"),
            started_at=OLD, restart_count=0, mounts=kw.pop("mounts", ({"type": "volume", "dest": "/data"},)), ips=("172.20.0.9",), project=project,
            service=service, config_files=tuple(files), workdir=workdir, env_files=tuple(kw.pop("env_files", ())), **kw)
        self.local[image] = image
        self.local.setdefault(ref, image)

    async def version(self) -> str:
        return "27.0.0"

    async def containers(self) -> list[ContainerInfo]:
        self.calls.append(("containers",))
        if "containers" in self.fail:
            raise self.fail["containers"]
        return list(self.ctrs.values())

    async def find(self, project: str, service: str) -> ContainerInfo | None:
        return next((c for c in self.ctrs.values() if c.project == project and c.service == service), None)

    async def image_info(self, ref: str) -> dict[str, Any] | None:
        i = self.local.get(ref)
        if i and ref in self.repo_digests:
            return {"id": i, "repo_digests": self.repo_digests[ref], "labels": {}}
        return {"id": i, "repo_digests": [f"{canon(ref)}@sha256:{'d' * 64}"] if not ref.startswith("sha256:") else [f"x/y@{ref}"], "labels": {}} if i else None

    def _resolved(self, ctx: ComposeCtx) -> str:
        if (ctx.project, ctx.service) in self.config_overrides:
            return self.config_overrides[(ctx.project, ctx.service)]
        for f in ctx.files:
            from pathlib import Path as P
            loc = compose_edit._locate(P(f).read_text().splitlines(keepends=True), ctx.service)
            if loc:
                val = loc[1].group(2).strip().strip("'\"")
                return re.sub(r"\$\{(\w+):?-([^}]*)\}", lambda m: m.group(2), val)
        raise DockerError("service not found")

    async def compose_config(self, ctx: ComposeCtx) -> dict[str, Any]:
        self.calls.append(("config", ctx.project, ctx.service))
        if "config" in self.fail:
            raise self.fail["config"]
        return {"services": {ctx.service: {"image": self._resolved(ctx)}}}

    async def compose_pull(self, ctx: ComposeCtx, timeout: float = 900) -> None:
        self.calls.append(("pull", ctx.project, ctx.service))
        if "pull" in self.fail:
            raise self.fail["pull"]
        ref = self._resolved(ctx)
        if ref in self.registry:
            self.local[ref] = self.registry[ref]

    async def compose_up(self, ctx: ComposeCtx, timeout: float = 300) -> None:
        self.calls.append(("up", ctx.project, ctx.service))
        if "up" in self.fail:
            raise self.fail["up"]
        for n, c in list(self.ctrs.items()):
            if c.project == ctx.project and c.service == ctx.service:
                ref = self._resolved(ctx)
                self.ctrs[n] = replace(c, image_id=self.local[ref], image_ref=ref, health="unhealthy" if n in self.unhealthy_after_up else "healthy")

    async def get(self, name: str) -> ContainerInfo | None:
        if name in self.fail_get:
            raise self.fail_get[name]
        return self.ctrs.get(name)

    async def container_action(self, name: str, action: str) -> None:
        self.calls.append(("action", action, name))
        if "action" in self.fail:
            raise self.fail["action"]
        c = self.ctrs[name]
        if self.action_noop:
            return
        if action == "stop":
            self.ctrs[name] = replace(c, running=False, state="exited", health=None)
        else:
            self.ctrs[name] = replace(c, running=True, state="running", restarting=False)

    async def logs(self, name: str, tail: int = 100) -> str:
        from app.core.redaction import redact
        return redact(self.log_text)

    async def pull_image(self, ref: str, timeout: float = 900) -> None:
        self.calls.append(("pull_image", ref))
        if ref in self.registry:
            self.local[ref] = self.registry[ref]

    async def exec_check(self, name: str, argv: list[str], timeout: float = 20) -> tuple[int, str]:
        self.calls.append(("exec", name, *argv))
        return 0, "ok"

    def mutating(self) -> list[tuple[str, ...]]:
        return [c for c in self.calls if c[0] in ("pull", "up", "pull_image")]


class FakeUnits:
    def __init__(self) -> None:
        self.units: dict[str, Unit] = {}
        self.rescans: list[set[str]] = []

    def add(self, unit_id: str, name: str, items: list[tuple[InventoryItem, ItemStatus | None]], vk: str = "vk1") -> None:
        self.units[unit_id] = Unit(unit_id, name, vk, tuple(items))

    def unit(self, unit_id: str) -> Unit | None:
        return self.units.get(unit_id)

    def candidates(self) -> list[Unit]:
        return [u for u in self.units.values() if any(s and s.status == "UPDATE_AVAILABLE" for _, s in u.items)]

    def match(self, item: InventoryItem, containers: list[ContainerInfo]) -> list[ContainerInfo]:
        return [c for c in containers if canon(c.image_ref) == canon(item.image)]

    async def rescan(self, unit_ids: set[str], trigger: str) -> None:
        self.rescans.append(unit_ids)


@dataclass
class FakeBackups:
    targets: dict[str, object] = field(default_factory=lambda: {"npm-data": object()})
    fail_run: bool = False
    verify_ok: bool = True
    runs: list[tuple[str, list[str], str]] = field(default_factory=list)
    pins: list[tuple[int, bool]] = field(default_factory=list)

    async def run(self, actor: Actor, kind: str, target_ids: list[str], *, trigger: str = "manual", force: bool = False, **_: Any) -> JobResult:
        self.runs.append((kind, target_ids, trigger))
        if self.fail_run:
            return JobResult(1, 1, "failed", (TargetResult(target_ids[0], "failed", error="dump failed"),))
        return JobResult(1, 1, "success", (TargetResult(target_ids[0], "success", artifact_id=77, size_bytes=10),))

    async def verify_artifact(self, actor: Actor, artifact_id: int) -> tuple[bool, str]:
        return self.verify_ok, "ok" if self.verify_ok else "checksum mismatch"

    async def pin(self, artifact_id: int, pinned: bool = True) -> None:
        self.pins.append((artifact_id, pinned))


class Events:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, str, str]] = []
        self.resolved: list[tuple[str, str]] = []

    async def emit(self, category: str, key: str, severity: str, title: str, body: str = "", group: str | None = None) -> None:
        self.emitted.append((category, key, severity))

    async def resolve(self, category: str, key: str, title: str, body: str = "") -> None:
        self.resolved.append((category, key))


def write_compose(root: Path, name: str, service: str, image: str) -> str:
    root.mkdir(parents=True, exist_ok=True)
    p = root / name
    p.write_text(f"services:\n  {service}:\n    image: {image}\n    restart: unless-stopped\n")
    return str(p)
