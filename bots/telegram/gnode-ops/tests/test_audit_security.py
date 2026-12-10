"""Regression tests for the rc1 audit security findings (see AUDIT-rc1.md)."""
from __future__ import annotations

import hashlib
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.core.config import load_settings, strict_bool, validate_docker_host
from app.core.exceptions import ConfigError, ConfirmationError, DockerError, PermissionDenied, ValidationError
from app.core.permissions import Actor, Permission, Role
from app.core.redaction import REDACTED, redact
from app.infrastructure.database.db import Database
from app.infrastructure.database.locks import LockManager
from app.infrastructure.docker import DockerClient
from app.infrastructure.docker.client import MAX_OUT, check_tag
from app.services.audit_manager.service import AuditManager
from app.services.confirmation import ConfirmationService
from app.services.docker_manager import DockerManager
from app.services.update_manager.github import GitHubError, validate_repo
from app.services.update_manager.registry import RegistryClient, RegistryError
from app.services.user_manager.service import UserManager
from tests.conftest import FakeClock
from tests.fake_docker import inspect_json
from tests.update_helpers import FakeDockerClient, img_id

BOSS, BOSS2 = Actor(1, Role.SUPER_ADMIN), Actor(2, Role.SUPER_ADMIN)
ADMIN, OPERATOR, READER = Actor(10, Role.ADMIN), Actor(20, Role.OPERATOR), Actor(30, Role.READ_ONLY)
BASE = {"TELEGRAM_BOT_TOKEN": "123456789:" + "A" * 35, "SUPER_ADMIN_IDS": "111"}


# ------------------------------------------------------------------ redaction
@pytest.mark.parametrize("raw,secret", [
    ("echo admin:Sup3rSecret | chpasswd", "Sup3rSecret"),
    ('echo "admin:Sup3rSecret" | sudo chpasswd', "Sup3rSecret"),
    ("chpasswd <<< admin:Sup3rSecret", "Sup3rSecret"),
    ("user: hunter2", "hunter2"),
    ("mysqldump -h db -u root -p hunter2 mydb", "hunter2"),
    ("token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signaturepart", "eyJhbGciOiJIUzI1NiJ9"),
    ("Cookie: session=abc123secret; theme=dark", "abc123secret"),
    ("session=abc123secret", "abc123secret"),
    ("Authorization: Token abc123secret", "abc123secret"),
    ('DB_PASSWORD="hunter2 secret tail"', "secret tail"),
    ("DB_PASSWORD='hunter2 secret tail'", "secret tail"),
])
def test_redaction_audit_gaps(raw: str, secret: str) -> None:
    out = redact(raw)
    assert secret not in out and REDACTED in out
    assert redact(out) == out          # idempotent


def test_redaction_keeps_plain_text() -> None:
    assert redact("container nextcloud restarted 3 times") == "container nextcloud restarted 3 times"


# ------------------------------------------------------------------ config
@pytest.mark.parametrize("env", [
    {"DRY_RUN": "banana"}, {"ALLOW_GROUPS": "maybe"}, {"ALLOWED_GROUP_IDS": "abc"},
    {"CONFIRMATION_TTL_SECONDS": "99999"}, {"SCAN_INTERVAL_MINUTES": "1"},
    {"ALLOW_GROUPS": "true"},                                   # groups on, no allow-list
    {"DOCKER_HOST": "tcp://8.8.8.8:2375"}, {"DOCKER_HOST": "tcp://example.com:2375"},
    {"DOCKER_HOST": "http://socket-proxy:2375"},
])
def test_late_parsed_config_errors_fail_startup(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError):
        load_settings({**BASE, **env})


def test_docker_host_allowed_forms() -> None:
    for ok in ("tcp://socket-proxy:2375", "tcp://127.0.0.1:2375", "tcp://172.20.0.2:2375",
               "unix:///var/run/docker.sock", "ssh://ace@host"):
        assert validate_docker_host(ok) == ok
    assert load_settings({**BASE, "SCAN_INTERVAL_MINUTES": "15"}).scan_interval_minutes == 15


def test_strict_bool() -> None:
    assert strict_bool("false") is False and strict_bool("true") is True and strict_bool(False) is False
    with pytest.raises(ConfigError):
        strict_bool("banana")
    with pytest.raises(ConfigError):
        strict_bool(1)


def test_read_only_cannot_read_logs() -> None:
    assert not READER.has(Permission.LOGS_VIEW)
    assert OPERATOR.has(Permission.LOGS_VIEW)


# ------------------------------------------------------------------ users
async def make_users(db: Database, bootstrap: list[int] | None = None) -> UserManager:
    um = UserManager(db, AuditManager(db), bootstrap_ids=bootstrap if bootstrap is not None else [1])
    await um.sync_roles()
    await um.ensure_bootstrap()
    return um


async def test_removed_bootstrap_super_admin_is_revoked(db: Database) -> None:
    um = await make_users(db, [1, 2])
    assert (await um.resolve(2)).role is Role.SUPER_ADMIN  # type: ignore[union-attr]
    um2 = UserManager(db, AuditManager(db), bootstrap_ids=[1])   # 2 removed from SUPER_ADMIN_IDS
    await um2.ensure_bootstrap()
    row = await um2.get(2)
    assert row and row["role"] == "read_only" and row["status"] == "blocked" and not row["is_bootstrap"]
    assert await um2.resolve(2) is None
    assert (await um2.resolve(1)).role is Role.SUPER_ADMIN  # type: ignore[union-attr]
    # empty bootstrap list revokes nobody (wiring bug must not lock everyone out)
    await UserManager(db, AuditManager(db), bootstrap_ids=[]).ensure_bootstrap()
    assert (await um2.resolve(1)) is not None


async def test_approve_unblock_block_state_guards(db: Database) -> None:
    um = await make_users(db)
    await um.register_pending(50)
    await um.approve(BOSS, 50, Role.ADMIN)
    with pytest.raises(ValidationError):            # stale approve must not reset an active admin
        await um.approve(BOSS, 50)
    assert (await um.resolve(50)).role is Role.ADMIN  # type: ignore[union-attr]
    with pytest.raises(ValidationError):            # stale unblock must not demote an active admin
        await um.unblock(BOSS, 50)
    await um.block(BOSS, 50)
    with pytest.raises(ValidationError):            # approve must not unblock
        await um.approve(BOSS, 50, Role.SUPER_ADMIN)
    with pytest.raises(ValidationError):            # double block is an error, not a toggle
        await um.block(BOSS, 50)
    await um.unblock(BOSS, 50)                      # blocked -> pending -> approve works
    await um.approve(BOSS, 50, Role.OPERATOR)
    assert (await um.resolve(50)).role is Role.OPERATOR  # type: ignore[union-attr]
    with pytest.raises(ValidationError):            # bootstrap admin cannot be approved/demoted via bot
        await um.approve(BOSS2, 1)


# ------------------------------------------------------------------ confirmations
async def test_confirmation_token_hashed_at_rest_and_reapproval_rejected(db: Database, clock: FakeClock) -> None:
    svc = ConfirmationService(db, 120, clock)
    token = await svc.create(BOSS, "op", "target", "hash", requires_second=True)
    row = await db.fetchone("SELECT token FROM confirmations")
    assert row and row["token"] != token
    assert row["token"] == hashlib.sha256(token.encode()).hexdigest()
    assert (await svc.peek(token)) is not None       # raw token still works for callers
    await svc.approve(token, BOSS2)
    with pytest.raises(ConfirmationError, match="already approved"):
        await svc.approve(token, Actor(3, Role.SUPER_ADMIN))
    conf = await svc.consume(token, BOSS, "op", "target", "hash")
    assert conf.token == token


async def test_confirmation_reject_and_approver_role_recheck(db: Database, clock: FakeClock) -> None:
    svc = ConfirmationService(db, 120, clock)
    token = await svc.create(BOSS, "op", "t", "h", requires_second=True)
    assert await svc.reject(token, BOSS) is False    # requester cannot reject own via approver path
    assert await svc.reject(token, BOSS2) is True
    with pytest.raises(ConfirmationError, match="already used"):
        await svc.consume(token, BOSS, "op", "t", "h")

    async def role_of(uid: int) -> Role | None:
        return Role.ADMIN if uid == 2 else None      # approver demoted after approving

    svc2 = ConfirmationService(db, 120, clock, role_of=role_of)
    token2 = await svc2.create(BOSS, "op", "t", "h", requires_second=True)
    await svc2.approve(token2, BOSS2)
    with pytest.raises(ConfirmationError, match="no longer holds"):
        await svc2.consume(token2, BOSS, "op", "t", "h")


# ------------------------------------------------------------------ docker manager / client
async def make_dm(db: Database, clock: FakeClock, tmp: Path, **kw: Any) -> tuple[DockerManager, FakeDockerClient, ConfirmationService]:
    d = FakeDockerClient()
    d.add("web", "p", "web", "x/web:1", img_id("a"), [], str(tmp))

    async def sleep(s: float) -> None:
        clock.advance(s)

    conf = ConfirmationService(db, 120, clock)
    dm = DockerManager(docker=d, db=db, locks=LockManager(db), audit=AuditManager(db, clock), confirmations=conf,
                       clock=clock, sleep=sleep, settle_timeout=10, **kw)
    return dm, d, conf


async def test_demoted_admin_cannot_execute_without_second_approver(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, d, _ = await make_dm(db, clock, tmp_path)
    _, token = await dm.request(ADMIN, "web", "restart")          # issued as admin, no second approver
    with pytest.raises(PermissionDenied):                          # same user, now operator
        await dm.execute(Actor(ADMIN.user_id, Role.OPERATOR), "web", "restart", token)
    assert [c for c in d.calls if c[0] == "action"] == []
    assert (await dm.execute(ADMIN, "web", "restart", token)).ok   # token not burned by the refusal


async def test_docker_action_holds_update_lock(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, d, _ = await make_dm(db, clock, tmp_path)
    seen: list[bool] = []
    orig = d.container_action

    async def checking(name: str, action: str) -> None:
        seen.append(await LockManager(db).is_locked("update"))
        await orig(name, action)

    d.container_action = checking  # type: ignore[method-assign]
    _, token = await dm.request(ADMIN, "web", "restart")
    assert (await dm.execute(ADMIN, "web", "restart", token)).ok
    assert seen == [True]                                          # lock held during the action
    assert not await LockManager(db).is_locked("update")           # and released after


async def test_self_protection_by_container_id(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, d, _ = await make_dm(db, clock, tmp_path, self_container_id="abcdef012345")
    d.ctrs["web"] = replace(d.ctrs["web"], id="abcdef012345" + "0" * 52)
    with pytest.raises(ValidationError, match="protected"):
        await dm.request(BOSS, "web", "stop")


def test_ctx_from_constrains_label_paths_to_gnode_root(tmp_path: Path) -> None:
    root = tmp_path / "gnode"
    (root / "proj").mkdir(parents=True)
    inside = root / "proj" / "docker-compose.yml"
    inside.write_text("services: {}\n")
    outside = tmp_path / "evil.yml"
    outside.write_text("services: {}\n")
    from app.infrastructure.docker.client import to_info
    good = to_info(inspect_json("web", files=str(inside), workdir=str(root / "proj")))
    assert DockerClient(binary="/bin/true", gnode_root=root).ctx_from(good).service == "s"
    bad = to_info(inspect_json("web", files=str(outside), workdir=str(tmp_path)))
    with pytest.raises(DockerError, match="outside GNODE_ROOT"):
        DockerClient(binary="/bin/true", gnode_root=root).ctx_from(bad)
    with pytest.raises(DockerError, match="outside GNODE_ROOT"):
        DockerClient(binary="/bin/true").ctx_from(bad, gnode_root=root)


def test_check_tag_rejects_yaml_injection() -> None:
    assert check_tag("1.2.3-alpine") == "1.2.3-alpine"
    for bad in ("1.2.3\n    privileged: true", "-rf", "a b", "", "x" * 200):
        with pytest.raises(ValidationError):
            check_tag(bad)


async def test_docker_output_streaming_cap(tmp_path: Path) -> None:
    script = tmp_path / "docker"
    script.write_text("#!/usr/bin/env python3\nimport sys\nsys.stdout.write('x' * 3_000_000)\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    client = DockerClient(binary=str(script))
    with pytest.raises(DockerError, match="more than"):
        await client._run(["version"])
    rc, out, _ = await client._run(["version"], overflow="truncate")
    assert rc == 0 and len(out) == MAX_OUT


def test_docker_client_rejects_plaintext_public_host() -> None:
    with pytest.raises(ValidationError):
        DockerClient(docker_host="tcp://example.com:2375")
    assert DockerClient(docker_host="tcp://socket-proxy:2375").docker_host == "tcp://socket-proxy:2375"


# ------------------------------------------------------------------ registry / github SSRF
class EvilRegistry:
    def __init__(self, realm: str | None = None, link: str | None = None) -> None:
        self.realm, self.link = realm, link
        self.app = web.Application()
        self.app.router.add_get("/token", self.token)
        self.app.router.add_route("*", "/v2/{repo:.+}/manifests/{tag}", self.manifest)
        self.app.router.add_get("/v2/{repo:.+}/tags/list", self.tags)
        self.server: TestServer | None = None

    def challenge(self) -> web.Response:
        assert self.server
        realm = self.realm or f"http://127.0.0.1:{self.server.port}/token"
        return web.Response(status=401, headers={"WWW-Authenticate": f'Bearer realm="{realm}",service="reg"'})

    async def token(self, req: web.Request) -> web.Response:
        return web.json_response({"token": "T0K", "expires_in": 300})

    async def manifest(self, req: web.Request) -> web.Response:
        if req.headers.get("Authorization") != "Bearer T0K":
            return self.challenge()
        return web.Response(status=200, headers={"Docker-Content-Digest": "sha256:" + "d" * 64})

    async def tags(self, req: web.Request) -> web.Response:
        if req.headers.get("Authorization") != "Bearer T0K":
            return self.challenge()
        headers = {"Link": f'<{self.link}>; rel="next"'} if self.link else {}
        return web.json_response({"tags": ["1.0.0", "2.0.0\nprivileged: true"]}, headers=headers)


async def _serve(rs: EvilRegistry) -> TestServer:
    rs.server = TestServer(rs.app)
    await rs.server.start_server()
    return rs.server


@pytest.mark.parametrize("realm", [
    "http://169.254.169.254/latest/meta-data/",
    "https://evil.example.com/token",
    "https://user:pass@auth.docker.io/token",
])
async def test_registry_evil_realm_refused(realm: str) -> None:
    rs = EvilRegistry(realm=realm)
    srv = await _serve(rs)
    try:
        async with aiohttp.ClientSession() as s:
            c = RegistryClient(s, credentials={"ghcr.io": ("bot", "s3cret")},
                               base_override={"ghcr.io": f"http://127.0.0.1:{srv.port}"})
            with pytest.raises(RegistryError, match=r"refused|not https|credentials"):
                await c.manifest_digest("ghcr.io/acme/web", "1.0.0")
    finally:
        await srv.close()


async def test_registry_evil_pagination_link_refused_and_bad_tags_dropped() -> None:
    rs = EvilRegistry(link="https://evil.example.com/v2/acme/web/tags/list?n=1000")
    srv = await _serve(rs)
    try:
        async with aiohttp.ClientSession() as s:
            c = RegistryClient(s, base_override={"ghcr.io": f"http://127.0.0.1:{srv.port}"})
            with pytest.raises(RegistryError, match="different origin"):
                await c.list_tags("ghcr.io/acme/web")
    finally:
        await srv.close()
    rs2 = EvilRegistry()
    srv2 = await _serve(rs2)
    try:
        async with aiohttp.ClientSession() as s:
            c = RegistryClient(s, base_override={"ghcr.io": f"http://127.0.0.1:{srv2.port}"})
            assert await c.list_tags("ghcr.io/acme/web") == ["1.0.0"]   # newline tag dropped
    finally:
        await srv2.close()


def test_registry_realm_allowlist_unit() -> None:
    c = RegistryClient.__new__(RegistryClient)
    c.base_override = {}
    assert c._validate_realm("docker.io", "https://auth.docker.io/token")
    assert c._validate_realm("ghcr.io", "https://ghcr.io/token")
    for host, realm in [("docker.io", "https://evil.example.com/token"),
                        ("ghcr.io", "http://ghcr.io/token"),
                        ("ghcr.io", "https://169.254.169.254/token")]:
        with pytest.raises(RegistryError):
            c._validate_realm(host, realm)


@pytest.mark.parametrize("repo", ["../..", "a/b/c", "a/..", "-bad/repo", "owner/re po", "owner/", "/repo"])
def test_github_repo_validation(repo: str) -> None:
    with pytest.raises(GitHubError):
        validate_repo(repo)


def test_github_repo_ok() -> None:
    assert validate_repo("acme/my.repo-1") == "acme/my.repo-1"


# ------------------------------------------------------------------ deployment files
def test_compose_default_posture_is_proxy_read_only_named_volumes() -> None:
    text = Path("docker-compose.yml").read_text()
    assert "DOCKER_HOST: tcp://socket-proxy:2375" in text
    assert "tecnativa/docker-socket-proxy:v0.5.0@sha256:" in text
    assert "POST: ${DOCKER_PROXY_POST:-0}" in text
    assert "gnode-data:/data" in text and "gnode-backups:/backups" in text
    assert "./data:/data" not in text
    # the socket is mounted exactly once (outside comments), read-only, by the proxy
    mounts = [ln for ln in text.splitlines() if "/var/run/docker.sock:/var/run/docker.sock" in ln
              and not ln.lstrip().startswith("#")]
    assert len(mounts) == 1
    assert "/var/run/docker.sock:/var/run/docker.sock:ro" in text
    assert "internal: true" in text


def test_dockerfile_and_ignores() -> None:
    dockerfile = Path("Dockerfile").read_text()
    assert dockerfile.count("@sha256:") == 2
    assert "config/*.json" in Path(".gitignore").read_text()
    dockerignore = Path(".dockerignore").read_text()
    assert "secrets" in dockerignore and "config/*.json" in dockerignore
    ci = Path(".github/workflows/ci.yml").read_text()
    assert "actions/checkout@" in ci and "checkout@v4" not in ci


def test_dockerfile_copies_app_readable_by_container_uid() -> None:
    # rc2 crash loop: a 0660 source file was unreadable by uid 10001 in the image.
    dockerfile = (Path(__file__).parent.parent / "Dockerfile").read_text()
    assert "COPY --chmod=755 app ./app" in dockerfile
