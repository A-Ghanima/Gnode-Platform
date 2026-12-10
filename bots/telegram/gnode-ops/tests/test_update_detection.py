from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.core.exceptions import ConfigError
from app.infrastructure.database.db import Database
from app.services.update_manager.checker import Checker
from app.services.update_manager.github import GitHubClient, GitHubError
from app.services.update_manager.inventory import load_inventory, parse_inventory
from app.services.update_manager.models import InventoryItem
from app.services.update_manager.notifier import UpdateNotifier
from app.services.update_manager.registry import RegistryClient, RegistryError
from tests.conftest import FakeClock
from tests.update_helpers import Events, FakeDockerClient, img_id

# =============================================================== inventory


def inv(**over: Any) -> dict[str, Any]:
    return {"services": [{"id": "web", "image": "acme/web", **over}]}


def test_inventory_defaults_and_validation() -> None:
    (it,), warns = parse_inventory(inv(stateful=True, backup={"cp": "x"}))
    assert it.kind == "service" and it.group == "web" and it.update_policy == "manual" and it.verify == {"type": "health"} and not it.critical
    assert any("legacy `backup` section is ignored" in w for w in warns)


@pytest.mark.parametrize("over,msg", [
    ({"id": "Bad_ID"}, "bad id"), ({"kind": "weird"}, "bad kind"), ({"image": ""}, "image is required"), ({"update_policy": "auto"}, "update_policy"),
    ({"github": "not a repo"}, "bad github"), ({"tag_regex": "("}, "valid regex"), ({"verify": {"type": "shell"}}, "verify.type"),
    ({"verify": {"type": "exec", "cmd": "ls"}}, "verify.cmd"), ({"verify": {"type": "http", "port": 99999}}, "port"),
    ({"containers": ["a b"]}, "containers"), ({"max_major_step": 0}, "max_major_step"), ({"surprise": 1}, "unknown field"),
    ({"version_probe": {"cmd": "x"}}, "version_probe"), ({"registry_tags": {}}, "registry_tags"),
])
def test_inventory_rejects_bad_entries(over: dict[str, Any], msg: str) -> None:
    with pytest.raises(ConfigError, match=msg):
        parse_inventory(inv(**over))


def test_inventory_duplicate_ids_and_shape() -> None:
    with pytest.raises(ConfigError, match="duplicate"):
        parse_inventory({"services": [{"id": "a", "image": "x"}, {"id": "a", "image": "y"}]})
    with pytest.raises(ConfigError, match="services"):
        parse_inventory({"nope": []})


def test_the_real_inventory_loads_unchanged_and_reports_what_needs_a_decision() -> None:
    real = Path("/home/claude/src/update-tracker/inventory.json")
    if not real.exists():
        pytest.skip("real inventory not present")
    items, warns = load_inventory(real)
    assert len(items) == 28 and sum(i.critical for i in items) == 8
    assert len([w for w in warns if "legacy `backup`" in w]) == 7          # 7 services have a legacy backup section to map


# =============================================================== registry (real HTTP, local server)
class RegistryServer:
    def __init__(self, require_basic: tuple[str, str] | None = None) -> None:
        self.require_basic = require_basic
        self.token_auth_headers: list[str | None] = []
        self.manifest_auth: list[str | None] = []
        self.app = web.Application()
        self.app.router.add_get("/token", self.token)
        self.app.router.add_route("*", "/v2/{repo:.+}/manifests/{tag}", self.manifest)
        self.app.router.add_get("/v2/{repo:.+}/tags/list", self.tags)
        self.server: TestServer | None = None

    async def token(self, req: web.Request) -> web.Response:
        auth = req.headers.get("Authorization")
        self.token_auth_headers.append(auth)
        if self.require_basic:
            import base64
            want = "Basic " + base64.b64encode(":".join(self.require_basic).encode()).decode()
            if auth != want:
                return web.Response(status=401)
        return web.json_response({"token": "T0K", "expires_in": 300})

    def _challenge(self) -> web.Response:
        assert self.server
        return web.Response(status=401, headers={"WWW-Authenticate": f'Bearer realm="http://127.0.0.1:{self.server.port}/token",service="reg"'})

    async def manifest(self, req: web.Request) -> web.Response:
        self.manifest_auth.append(req.headers.get("Authorization"))
        if req.headers.get("Authorization") != "Bearer T0K":
            return self._challenge()
        if req.match_info["tag"] == "missing":
            return web.Response(status=404)
        return web.Response(status=200, headers={"Docker-Content-Digest": "sha256:" + "d" * 64})

    async def tags(self, req: web.Request) -> web.Response:
        if req.headers.get("Authorization") != "Bearer T0K":
            return self._challenge()
        if "page2" in req.query_string or req.query.get("last"):
            return web.json_response({"tags": ["1.0.2", "1.0.3"]})
        return web.json_response({"tags": ["1.0.0", "1.0.1"]}, headers={"Link": '</v2/acme/web/tags/list?n=1000&last=1.0.1&page2=1>; rel="next"'})


@pytest.fixture
async def reg_session() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as s:
        yield s


async def serve(rs: RegistryServer) -> TestServer:
    rs.server = TestServer(rs.app)
    await rs.server.start_server()
    return rs.server


async def test_registry_anonymous_token_flow_digest_tags_pagination_and_404(reg_session: aiohttp.ClientSession) -> None:
    rs = RegistryServer()
    srv = await serve(rs)
    try:
        c = RegistryClient(reg_session, base_override={"ghcr.io": f"http://127.0.0.1:{srv.port}"})
        assert await c.manifest_digest("ghcr.io/acme/web", "1.0.0") == "sha256:" + "d" * 64
        assert await c.tag_exists("ghcr.io/acme/web", "missing") is False
        assert await c.list_tags("ghcr.io/acme/web") == ["1.0.0", "1.0.1", "1.0.2", "1.0.3"]
        assert rs.token_auth_headers[0] is None                       # anonymous: no credentials sent
    finally:
        await srv.close()


async def test_c9_private_registry_works_with_credentials_and_fails_clearly_without(reg_session: aiohttp.ClientSession) -> None:
    rs = RegistryServer(require_basic=("bot", "s3cretpat"))
    srv = await serve(rs)
    base = {"ghcr.io": f"http://127.0.0.1:{srv.port}"}
    try:
        with pytest.raises(RegistryError, match="token endpoint HTTP 401"):
            await RegistryClient(reg_session, base_override=base).manifest_digest("ghcr.io/acme/web", "1")
        ok = RegistryClient(reg_session, credentials={"ghcr.io": ("bot", "s3cretpat")}, base_override=base)
        assert (await ok.manifest_digest("ghcr.io/acme/web", "1")).startswith("sha256:")
        bad = RegistryClient(reg_session, credentials={"ghcr.io": ("bot", "wrong")}, base_override=base)
        with pytest.raises(RegistryError, match="credentials rejected"):
            await bad.manifest_digest("ghcr.io/acme/web", "1")
    finally:
        await srv.close()


async def test_c9_credentials_are_only_used_for_their_own_registry(reg_session: aiohttp.ClientSession) -> None:
    rs = RegistryServer()
    srv = await serve(rs)
    try:
        url = f"http://127.0.0.1:{srv.port}"
        c = RegistryClient(reg_session, credentials={"ghcr.io": ("bot", "s3cretpat")}, base_override={"docker.io": url})
        await c.manifest_digest("acme/web", "1")                       # docker.io host: ghcr credentials must not be sent
        assert rs.token_auth_headers == [None]
    finally:
        await srv.close()


async def test_registry_network_failure_is_a_registry_error(reg_session: aiohttp.ClientSession) -> None:
    c = RegistryClient(reg_session, timeout=2, base_override={"ghcr.io": "http://127.0.0.1:1"})
    with pytest.raises(RegistryError):
        await c.manifest_digest("ghcr.io/a/b", "1")


# =============================================================== GitHub (real HTTP, local server)
class GhServer:
    def __init__(self) -> None:
        self.hits: list[str] = []
        self.status_override: int | None = None
        self.app = web.Application()
        self.app.router.add_get("/repos/{o}/{r}/releases/latest", self.latest)
        self.app.router.add_get("/repos/{o}/{r}/releases", self.releases)
        self.app.router.add_get("/repos/{o}/{r}/tags", self.tags)
        self.remaining = 100

    def _h(self) -> dict[str, str]:
        return {"X-RateLimit-Remaining": str(self.remaining), "X-RateLimit-Limit": "60", "X-RateLimit-Reset": "9999999999"}

    async def latest(self, req: web.Request) -> web.Response:
        self.hits.append(req.path)
        if self.status_override:
            return web.Response(status=self.status_override, headers=self._h())
        if req.match_info["o"] == "gone":
            return web.Response(status=404, headers=self._h())
        if req.headers.get("If-None-Match") == '"e1"':
            return web.Response(status=304, headers=self._h())
        return web.json_response({"tag_name": "v1.4.0", "name": "1.4", "html_url": "u", "prerelease": False}, headers={**self._h(), "ETag": '"e1"'})

    async def releases(self, req: web.Request) -> web.Response:
        self.hits.append(req.path)
        return web.json_response([{"tag_name": "v2.0.0-rc1", "prerelease": False, "draft": False}, {"tag_name": "v1.9.0", "prerelease": False, "draft": False},
                                  {"tag_name": "v1.10.0", "prerelease": False, "draft": False}, {"tag_name": "v3.0.0", "prerelease": True, "draft": False}], headers=self._h())

    async def tags(self, req: web.Request) -> web.Response:
        self.hits.append(req.path)
        return web.json_response([{"name": "1.2.0"}, {"name": "1.3.0-beta.1"}, {"name": "1.2.5"}, {"name": "nightly"}], headers=self._h())


async def gh(db: Database, srv: TestServer, session: aiohttp.ClientSession, **kw: Any) -> GitHubClient:
    return GitHubClient(session, db, api_url=f"http://127.0.0.1:{srv.port}", **kw)


async def test_github_latest_release_cached_then_revalidated_with_etag(db: Database, reg_session: aiohttp.ClientSession) -> None:
    g = GhServer()
    srv = TestServer(g.app)
    await srv.start_server()
    try:
        c = await gh(db, srv, reg_session, cache_ttl_minutes=30)
        assert (await c.latest_release("o/r"))["version"] == "1.4.0"
        await c.latest_release("o/r")
        assert len(g.hits) == 1                                        # served from cache inside the TTL
        c2 = await gh(db, srv, reg_session, cache_ttl_minutes=0)
        assert (await c2.latest_release("o/r"))["tag"] == "v1.4.0" and len(g.hits) == 2      # 304 revalidation
    finally:
        await srv.close()


async def test_github_regex_mode_skips_prereleases_and_orders_numerically(db: Database, reg_session: aiohttp.ClientSession) -> None:
    g = GhServer()
    srv = TestServer(g.app)
    await srv.start_server()
    try:
        c = await gh(db, srv, reg_session)
        rel = await c.latest_release("o/r", "releases", r"^v\d")
        assert rel["tag"] == "v1.10.0"          # not v2.0.0-rc1 (C-8) and not 1.9.0 (numeric, not lexical)
    finally:
        await srv.close()


async def test_github_tags_fallback_ignores_prerelease_and_non_version_tags(db: Database, reg_session: aiohttp.ClientSession) -> None:
    g = GhServer()
    srv = TestServer(g.app)
    await srv.start_server()
    try:
        rel = await (await gh(db, srv, reg_session)).latest_release("gone/r")      # /releases/latest is 404 -> tags
        assert rel["tag"] == "1.2.5"
    finally:
        await srv.close()


async def test_github_rate_limit_and_errors_degrade_to_cache_or_a_clear_error(db: Database, reg_session: aiohttp.ClientSession) -> None:
    g = GhServer()
    srv = TestServer(g.app)
    await srv.start_server()
    try:
        c = await gh(db, srv, reg_session, cache_ttl_minutes=0)
        await c.latest_release("o/r")                                   # populates cache
        g.status_override = 403
        assert (await c.latest_release("o/r"))["tag"] == "v1.4.0"       # forbidden -> stale cache
        c_nocache = await gh(db, srv, reg_session)
        with pytest.raises(GitHubError, match="rate limited"):
            await c_nocache.latest_release("x/y")
        g.status_override = None
        g.remaining = 1
        c_low = await gh(db, srv, reg_session, min_remaining=5)
        await c_low.latest_release("p/q")                               # first call records the (low) rate-limit headers
        with pytest.raises(GitHubError, match="rate limit exhausted"):
            await c_low.latest_release("other/repo")
    finally:
        await srv.close()


# =============================================================== checker
class FakeReg:
    def __init__(self) -> None:
        self.digest: dict[tuple[str, str], str] = {}
        self.tags: dict[str, list[str]] = {}
        self.existing: set[tuple[str, str]] = set()
        self.fail = False

    async def manifest_digest(self, image: str, tag: str) -> str:
        if self.fail:
            raise RegistryError("registry down")
        if (image, tag) not in self.digest:
            raise RegistryError(f"{image}:{tag} not found")
        return self.digest[(image, tag)]

    async def tag_exists(self, image: str, tag: str) -> bool:
        return (image, tag) in self.existing

    async def list_tags(self, image: str) -> list[str]:
        if self.fail:
            raise RegistryError("registry down")
        return self.tags.get(image, [])


class FakeGh:
    def __init__(self) -> None:
        self.rel: dict[str, dict[str, Any]] = {}
        self.fail = False

    async def latest_release(self, repo: str, mode: str = "releases", tag_regex: str | None = None, max_pages: int = 3) -> dict[str, Any]:
        if self.fail:
            raise GitHubError("boom")
        if repo not in self.rel:
            raise GitHubError("repository or release not found")
        return self.rel[repo]


def release(tag: str) -> dict[str, Any]:
    v = tag.lstrip("v")
    return {"tag": tag, "version": v, "name": tag, "published_at": None, "body": "", "url": "u", "prerelease": False}


def make(db: Database, clock: FakeClock, items: list[InventoryItem]) -> tuple[Checker, FakeDockerClient, FakeReg, FakeGh]:
    d, r, g = FakeDockerClient(), FakeReg(), FakeGh()
    return Checker(db, d, items, g, r, clock=clock), d, r, g


def pinned_item(**kw: Any) -> InventoryItem:
    return InventoryItem("web", "Web", "ghcr.io/acme/web", github="acme/web", group="web", **kw)


def add_web(d: FakeDockerClient, tag: str = "1.2.3", image: str = "a") -> None:
    d.add("web", "p", "web", f"ghcr.io/acme/web:{tag}", img_id(image), [], "/w")
    d.repo_digests[img_id(image)] = [f"ghcr.io/acme/web@sha256:{image * 64}"]


async def test_pinned_update_found_via_github_release_and_registry_tag(db: Database, clock: FakeClock) -> None:
    c, d, r, g = make(db, clock, [pinned_item()])
    add_web(d)
    g.rel["acme/web"] = release("v1.2.4")
    r.existing = {("ghcr.io/acme/web", "1.2.4")}
    await c.scan()
    (u,) = c.candidates()
    st = u.items[0][1]
    assert st and st.status == "UPDATE_AVAILABLE" and st.target_tag == "1.2.4" and st.pinned and u.vk


async def test_c8_a_release_candidate_is_not_offered(db: Database, clock: FakeClock) -> None:
    c, d, r, _g = make(db, clock, [InventoryItem("web", "Web", "ghcr.io/acme/web", group="web")])
    add_web(d)
    r.tags = {"ghcr.io/acme/web": ["1.2.3", "1.2.4-rc1", "1.3.0-beta.2"]}
    await c.scan()
    assert c.candidates() == [] and c.unit_views()[0]["status"] == "UP_TO_DATE"
    r.tags = {"ghcr.io/acme/web": ["1.2.3", "1.2.4-rc1", "1.2.4"]}
    await c.scan()
    assert c.unit("web").items[0][1].target_tag == "1.2.4"                 # type: ignore[union-attr]


async def test_release_without_docker_tag_is_reported_separately(db: Database, clock: FakeClock) -> None:
    c, d, _r, g = make(db, clock, [pinned_item()])
    add_web(d)
    g.rel["acme/web"] = release("v1.2.9")
    await c.scan()
    assert c.unit_views()[0]["status"] == "RELEASE_AVAILABLE" and c.candidates() == []


async def test_floating_tag_compares_digests(db: Database, clock: FakeClock) -> None:
    c, d, r, _g = make(db, clock, [InventoryItem("n", "Nginx", "nginx", group="n")])
    d.add("n", "p", "n", "nginx:alpine", img_id("a"), [], "/w")
    d.repo_digests[img_id("a")] = ["nginx@sha256:" + "a" * 64]
    r.digest[("docker.io/library/nginx", "alpine")] = "sha256:" + "a" * 64
    await c.scan()
    assert c.unit_views()[0]["status"] == "UP_TO_DATE"
    r.digest[("docker.io/library/nginx", "alpine")] = "sha256:" + "b" * 64
    await c.scan()
    (u,) = c.candidates()
    st = u.items[0][1]
    assert st and st.status == "UPDATE_AVAILABLE" and not st.pinned


async def test_missing_container_and_custom_and_digest_only(db: Database, clock: FakeClock) -> None:
    items = [InventoryItem("gone", "Gone", "x/gone", group="gone"), InventoryItem("cust", "Custom", "", kind="custom", group="cust", containers=("mine",)),
             InventoryItem("dg", "Digest", "x/dg", group="dg")]
    c, d, _r, _g = make(db, clock, items)
    d.add("mine", "p", "mine", "local/mine:1", img_id("c"), [], "/w")
    d.add("dg", "p", "dg", "x/dg@sha256:" + "e" * 64, img_id("e"), [], "/w")
    await c.scan()
    st = {v["id"]: v for v in c.unit_views()}
    assert st["gone"]["status"] == "UNAVAILABLE" and st["cust"]["status"] == "UNTRACKED" and st["dg"]["status"] == "UNAVAILABLE"


async def test_registry_and_github_failures_become_error_status_not_a_crash(db: Database, clock: FakeClock) -> None:
    c, d, r, g = make(db, clock, [pinned_item()])
    add_web(d)
    r.fail = True
    res = await c.scan()
    assert res["errors"] == 1 and "registry" in res["failures"] and c.unit_views()[0]["status"] == "ERROR"
    r.fail = False
    g.fail = True
    r.tags = {"ghcr.io/acme/web": ["1.2.3"]}
    res = await c.scan()
    assert res["errors"] == 0 and c.unit_views()[0]["status"] == "UP_TO_DATE"      # github failure only warns


async def test_results_are_persisted_reloaded_and_pruned(db: Database, clock: FakeClock) -> None:
    c, d, r, g = make(db, clock, [pinned_item()])
    add_web(d)
    g.rel["acme/web"] = release("v1.2.4")
    r.existing = {("ghcr.io/acme/web", "1.2.4")}
    for _ in range(8):
        clock.advance(60)
        await c.scan()
    assert (await db.fetchone("SELECT COUNT(*) AS n FROM update_checks"))["n"] == 5          # type: ignore[index]
    c2 = Checker(db, d, [pinned_item()], g, r, clock=clock)
    await c2.load()
    assert c2.unit_views()[0]["status"] == "UPDATE_AVAILABLE" and c2.unit_views()[0]["vk"] == c.unit_views()[0]["vk"]


async def test_version_key_changes_with_the_target_and_dismissal_is_per_version(db: Database, clock: FakeClock) -> None:
    c, d, r, g = make(db, clock, [pinned_item()])
    add_web(d)
    g.rel["acme/web"] = release("v1.2.4")
    r.existing = {("ghcr.io/acme/web", "1.2.4"), ("ghcr.io/acme/web", "1.2.5")}
    await c.scan()
    vk1 = c.unit_views()[0]["vk"]
    await c.dismiss("web", vk1, 10)
    assert c.new_update_notices() == []
    g.rel["acme/web"] = release("v1.2.5")
    await c.scan()
    assert c.unit_views()[0]["vk"] != vk1 and len(c.new_update_notices()) == 1
    c2 = Checker(db, d, [pinned_item()], g, r, clock=clock)
    await c2.load()
    assert ("web", vk1) in c2._dismissed                                 # survives a restart


async def test_unit_groups_combine_several_items(db: Database, clock: FakeClock) -> None:
    items = [InventoryItem("a", "A", "x/a", group="g", group_name="Group"), InventoryItem("b", "B", "x/b", group="g")]
    c, _d, _r, _g = make(db, clock, items)
    assert [v["id"] for v in c.unit_views()] == ["g"] and c.unit_views()[0]["name"] == "Group" and c.unit_views()[0]["status"] == "PENDING"


async def test_validate_inventory_reports_problems(db: Database, clock: FakeClock) -> None:
    c, d, r, g = make(db, clock, [pinned_item(), InventoryItem("n", "N", "x/n", group="n")])
    add_web(d)
    g.rel["acme/web"] = release("v1.2.4")
    r.digest[("ghcr.io/acme/web", "1.2.3")] = "sha256:" + "a" * 64
    out = {name: level for level, name, _ in await c.validate()}
    assert out["N"] == "fail" or out["N"] == "warn"


# =============================================================== announcements
async def test_each_update_is_announced_once_and_legacy_keys_are_honoured(db: Database, clock: FakeClock) -> None:
    c, d, r, g = make(db, clock, [pinned_item(), InventoryItem("old", "Old", "ghcr.io/acme/old", github="acme/old", group="old")])
    add_web(d)
    d.add("old", "p", "old", "ghcr.io/acme/old:1.0.0", img_id("f"), [], "/w")
    d.repo_digests[img_id("f")] = ["ghcr.io/acme/old@sha256:" + "f" * 64]
    g.rel["acme/web"], g.rel["acme/old"] = release("v1.2.4"), release("v1.0.1")
    r.existing = {("ghcr.io/acme/web", "1.2.4"), ("ghcr.io/acme/old", "1.0.1")}
    await c.scan()
    ev = Events()
    legacy_vk = next(v["vk"] for v in c.unit_views() if v["id"] == "old")
    await db.execute("INSERT INTO notifications(fingerprint,category,severity,title,status,created_at,due_at) VALUES (?,?,?,?,?,?,?)",
                     (f"upd:old:{legacy_vk}", "update.update", "info", "legacy", "sent", 1, 1))
    n = UpdateNotifier(db, c, ev)
    assert await n.announce_new() == 1 and [e[1].split(":")[0] for e in ev.emitted] == ["web"]
    assert ev.emitted[0][2] == "info"
