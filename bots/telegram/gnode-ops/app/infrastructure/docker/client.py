"""The only code that talks to Docker. Every call is a *fixed argv* executed without a shell.

What the typed API deliberately does NOT offer: `compose down`, volume/network/image prune or removal, `docker run`,
`docker exec` of anything that came from a chat message. Container operations are limited to start / stop / restart on a
validated container name; compose mutation is limited to `pull <service>` and `up -d --no-deps <service>`.
`exec_check` exists for inventory-defined health checks only (the argv comes from the admin-owned inventory file).

The Docker socket is high risk (it is root on the host): `docker_host` lets the deployment point this client at a
socket proxy (tcp://socket-proxy:2375) instead. See docs/SECURITY.md for what a proxy can and cannot restrict.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.config import validate_docker_host
from app.core.exceptions import ConfigError, DockerError, DockerUnavailable, ValidationError
from app.core.redaction import ev, redact

log = logging.getLogger("docker")

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
IMAGE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,254}$")
ACTIONS = ("start", "stop", "restart")
MAX_OUT = 2_000_000
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")   # Docker tag charset; no newline/YAML can pass
_ID_RE = re.compile(r"^[0-9a-f]{1,64}$")


def check_tag(tag: str) -> str:
    """Validate a Docker image tag before it is interpolated anywhere (compose files included)."""
    if not isinstance(tag, str) or not TAG_RE.match(tag):
        raise ValidationError("invalid image tag")
    return tag


@dataclass(frozen=True)
class ComposeCtx:
    project: str
    workdir: str
    files: tuple[str, ...]
    env_files: tuple[str, ...]
    service: str


@dataclass(frozen=True)
class ContainerInfo:
    id: str
    name: str
    image_ref: str
    image_id: str
    state: str | None
    running: bool
    restarting: bool
    health: str | None
    started_at: str | None
    restart_count: int
    mounts: tuple[dict[str, Any], ...] = ()
    ips: tuple[str, ...] = ()
    project: str | None = None
    service: str | None = None
    config_files: tuple[str, ...] = ()
    workdir: str | None = None
    env_files: tuple[str, ...] = ()
    labels: dict[str, str] = field(default_factory=dict)


def parse_ts(s: str | None) -> float:
    if not s or s.startswith("0001"):
        return 0.0
    s = re.sub(r"(\.\d{1,6})\d*Z$", r"\1+00:00", s).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return 0.0


def _split(v: str | None) -> tuple[str, ...]:
    return tuple(x for x in (v or "").split(",") if x)


def to_info(d: dict[str, Any]) -> ContainerInfo:
    if not isinstance(d, dict) or not d.get("Id") or not d.get("Name"):
        raise DockerError("docker inspect returned a malformed container record")
    cfg, st = d.get("Config") or {}, d.get("State") or {}
    lab = cfg.get("Labels") or {}
    nets = (d.get("NetworkSettings") or {}).get("Networks") or {}
    return ContainerInfo(
        id=d["Id"], name=d["Name"].lstrip("/"), image_ref=cfg.get("Image", ""), image_id=d.get("Image", ""),
        state=st.get("Status"), running=bool(st.get("Running")), restarting=bool(st.get("Restarting")),
        health=(st.get("Health") or {}).get("Status"), started_at=st.get("StartedAt"), restart_count=int(d.get("RestartCount", 0)),
        mounts=tuple({"type": m.get("Type"), "dest": m.get("Destination")} for m in d.get("Mounts") or []),
        ips=tuple(n["IPAddress"] for n in nets.values() if n.get("IPAddress")),
        project=lab.get("com.docker.compose.project"), service=lab.get("com.docker.compose.service"),
        config_files=_split(lab.get("com.docker.compose.project.config_files")), workdir=lab.get("com.docker.compose.project.working_dir"),
        env_files=_split(lab.get("com.docker.compose.project.environment_file")), labels=dict(lab),
    )


def check_name(name: str, what: str = "container name") -> str:
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ValidationError(f"invalid {what}")
    return name


class DockerClient:
    def __init__(self, docker_host: str | None = None, docker_config: str | None = None, binary: str | None = None,
                 gnode_root: str | Path | None = None) -> None:
        try:
            self.docker_host = validate_docker_host(docker_host)
        except ConfigError as e:
            raise ValidationError(str(e)) from e
        self.docker_config = docker_config
        self.binary = binary or shutil.which("docker") or "docker"
        # When set (bootstrap should pass settings.gnode_root), label-supplied compose paths
        # must resolve inside it; see ctx_from.
        self.gnode_root = Path(gnode_root) if gnode_root else None

    def _env(self) -> dict[str, str]:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", "HOME": os.environ.get("HOME", "/tmp")}  # noqa: S108  # nosec B108
        if self.docker_host:
            env["DOCKER_HOST"] = self.docker_host
        if self.docker_config:
            env["DOCKER_CONFIG"] = self.docker_config        # a directory path only: this code never reads the credentials
        return env

    async def _run(self, args: list[str], timeout: float = 60, overflow: str = "kill") -> tuple[int, str, str]:
        """Run fixed argv, streaming output with a hard memory cap.

        overflow="kill" (default): a process producing more than MAX_OUT on either stream is
        killed and reported -- output is never buffered unboundedly first. overflow="truncate":
        keep the first MAX_OUT bytes and drain/discard the rest (pull/up/logs, where verbose
        progress must not fail the operation but must not OOM the 256 MB container either)."""
        argv = [self.binary, *args]
        ev(log, "docker.exec", argv=" ".join(argv[1:6]))
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL, env=self._env())
        except FileNotFoundError as e:
            raise DockerUnavailable("docker CLI not found in this image") from e
        assert proc.stdout is not None and proc.stderr is not None
        bufs: dict[str, bytearray] = {"out": bytearray(), "err": bytearray()}
        over: list[str] = []

        async def pump(stream: asyncio.StreamReader, key: str) -> None:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    return
                room = MAX_OUT - len(bufs[key])
                if room > 0:
                    bufs[key] += chunk[:room]
                if len(chunk) > room and key not in over:
                    over.append(key)
                    if overflow == "kill":
                        with contextlib.suppress(ProcessLookupError):
                            proc.kill()
                        return

        try:
            await asyncio.wait_for(asyncio.gather(pump(proc.stdout, "out"), pump(proc.stderr, "err"), proc.wait()), timeout)
        except TimeoutError as e:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            raise DockerError(f"docker {args[0]} timed out after {int(timeout)}s") from e
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            raise
        if over and overflow == "kill":
            raise DockerError(f"docker {args[0]} produced more than {MAX_OUT} bytes of output and was stopped")
        assert proc.returncode is not None
        return proc.returncode, bytes(bufs["out"]).decode(errors="replace"), bytes(bufs["err"]).decode(errors="replace")

    async def _d(self, *args: str, timeout: float = 60, overflow: str = "kill") -> str:
        rc, out, err = await self._run(list(args), timeout, overflow)
        if rc != 0:
            msg = redact(err.strip())[:300]
            if "Cannot connect to the Docker daemon" in err or "permission denied" in err.lower():
                raise DockerUnavailable(f"docker daemon not reachable: {msg}")
            raise DockerError(f"docker {args[0]} failed: {msg}")
        return out

    # ------------------------------------------------------------------ read-only
    async def version(self) -> str:
        return (await self._d("version", "--format", "{{.Server.Version}}", timeout=10)).strip()

    async def containers(self) -> list[ContainerInfo]:
        ids = (await self._d("ps", "-aq", "--no-trunc")).split()
        if not ids:
            return []
        if not all(_ID_RE.match(i) for i in ids):
            raise DockerError("docker ps returned a malformed container id")
        out: list[ContainerInfo] = []
        for i in range(0, len(ids), 100):      # bounded argv and bounded inspect output per call
            out += [to_info(d) for d in json.loads(await self._d("inspect", *ids[i:i + 100]))]
        return out

    async def get(self, name: str) -> ContainerInfo | None:
        check_name(name)
        rc, out, _ = await self._run(["inspect", "--type", "container", name], 30)
        return to_info(json.loads(out)[0]) if rc == 0 else None

    async def find(self, project: str, service: str) -> ContainerInfo | None:
        ids = (await self._d("ps", "-aq", "--no-trunc", "--filter", f"label=com.docker.compose.project={check_name(project, 'project')}",
                             "--filter", f"label=com.docker.compose.service={check_name(service, 'service')}")).split()
        return to_info(json.loads(await self._d("inspect", ids[0]))[0]) if ids else None

    async def image_info(self, ref: str) -> dict[str, Any] | None:
        if not IMAGE_REF_RE.match(ref):
            raise ValidationError("invalid image reference")
        rc, out, _ = await self._run(["image", "inspect", ref], 30)
        if rc != 0:
            return None
        d = json.loads(out)[0]
        return {"id": d["Id"], "repo_digests": d.get("RepoDigests") or [], "labels": (d.get("Config") or {}).get("Labels") or {}}

    async def logs(self, name: str, tail: int = 100) -> str:
        check_name(name)
        rc, out, err = await self._run(["logs", "--tail", str(max(1, min(int(tail), 500))), name], 30, overflow="truncate")
        if rc != 0:
            raise DockerError(f"docker logs failed: {redact(err.strip())[:200]}")
        return redact(out + err)

    # ------------------------------------------------------------------ the only mutations
    async def container_action(self, name: str, action: str) -> None:
        if action not in ACTIONS:
            raise ValidationError(f"container action must be one of {ACTIONS}")
        await self._d(action, check_name(name), timeout=120)

    async def pull_image(self, ref: str, timeout: float = 900) -> None:
        if not IMAGE_REF_RE.match(ref):
            raise ValidationError("invalid image reference")
        await self._d("pull", ref, timeout=timeout, overflow="truncate")

    def ctx_from(self, c: ContainerInfo, gnode_root: str | Path | None = None) -> ComposeCtx:
        """Compose context from container labels. Labels are attacker-influenceable (anyone who can
        create a container can forge them), so when a root is known every label path must resolve
        inside it. Bootstrap must pass settings.gnode_root (constructor or here); without a root
        only existence/name checks apply, which is the pre-rc2 behaviour."""
        if not (c.project and c.service and c.config_files and c.workdir):
            raise DockerError("container was not created by Docker Compose (labels missing)")
        check_name(c.project, "project")
        check_name(c.service, "service")
        root = Path(gnode_root) if gnode_root else self.gnode_root
        root_real = os.path.realpath(root) if root else None
        for f in (*c.config_files, *c.env_files, c.workdir):
            if not os.path.isabs(f):
                raise DockerError(f"compose label path is not absolute: {f}")
            if root_real is not None:
                real = os.path.realpath(f)
                if real != root_real and not real.startswith(root_real + os.sep):
                    raise DockerError(f"compose path {f} is outside GNODE_ROOT ({root}); refusing forged labels")
        for f in (*c.config_files, *c.env_files):
            if not os.path.isfile(f):
                raise DockerError(f"compose file not visible to the bot: {f} (mount GNODE_ROOT at the same path)")
        if not os.path.isdir(c.workdir):
            raise DockerError(f"project directory not visible to the bot: {c.workdir}")
        return ComposeCtx(c.project, c.workdir, c.config_files, c.env_files, c.service)

    def _compose_argv(self, ctx: ComposeCtx) -> list[str]:
        argv = ["compose", "--project-name", ctx.project, "--project-directory", ctx.workdir]
        for e in ctx.env_files:
            argv += ["--env-file", e]
        for f in ctx.files:
            argv += ["-f", f]
        return argv

    async def _compose(self, ctx: ComposeCtx, tail: list[str], timeout: float, overflow: str = "kill") -> str:
        rc, out, err = await self._run(self._compose_argv(ctx) + tail, timeout, overflow)
        if rc != 0:
            raise DockerError(f"compose {tail[0]} failed: {redact((err or out).strip())[-500:]}")
        return out

    async def compose_config(self, ctx: ComposeCtx) -> dict[str, Any]:
        cfg: dict[str, Any] = json.loads(await self._compose(ctx, ["config", "--format", "json"], 60))
        return cfg

    async def compose_pull(self, ctx: ComposeCtx, timeout: float = 900) -> None:
        await self._compose(ctx, ["pull", ctx.service], timeout, overflow="truncate")

    async def compose_up(self, ctx: ComposeCtx, timeout: float = 300) -> None:
        await self._compose(ctx, ["up", "-d", "--no-deps", ctx.service], timeout, overflow="truncate")

    async def exec_check(self, name: str, argv: list[str], timeout: float = 20, user: str | None = None) -> tuple[int, str]:
        """Inventory-defined health check / version probe only. Never reachable from chat input."""
        if (not argv or len(argv) > 64
                or not all(isinstance(a, str) and "\x00" not in a and len(a) <= 4096 for a in argv)):
            raise ValidationError("exec check must be a non-empty list of at most 64 short strings")
        pre = ["--user", check_name(user, "user")] if user else []
        rc, out, err = await self._run(["exec", *pre, check_name(name), *argv], timeout)
        return rc, redact(out + err)
