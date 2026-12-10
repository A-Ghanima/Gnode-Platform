from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from app.core.exceptions import Busy, ConfirmationError, DockerError, PermissionDenied
from app.core.permissions import Actor, Role
from app.infrastructure.database.db import Database
from app.infrastructure.database.locks import LockManager
from app.services.audit_manager.service import AuditManager
from app.services.confirmation import ConfirmationService
from app.services.update_manager.engine import UpdateEngine
from app.services.update_manager.models import InventoryItem, ItemStatus, UpdateSettings
from tests.conftest import FakeClock
from tests.update_helpers import Events, FakeBackups, FakeDockerClient, FakeUnits, img_id, write_compose

ADMIN = Actor(10, Role.ADMIN, "admin")
ADMIN2 = Actor(11, Role.ADMIN, "admin2")
BOSS = Actor(1, Role.SUPER_ADMIN, "boss")
BOSS2 = Actor(2, Role.SUPER_ADMIN, "boss2")
OPERATOR = Actor(20, Role.OPERATOR, "op")
READER = Actor(30, Role.READ_ONLY, "ro")


@dataclass
class Env:
    engine: UpdateEngine
    docker: FakeDockerClient
    units: FakeUnits
    events: Events
    backups: FakeBackups
    confirmations: ConfirmationService
    db: Database
    root: Path
    clock: FakeClock
    sleeps: list[float]


async def build(db: Database, clock: FakeClock, tmp: Path, *, dry_run: bool = False, backups: FakeBackups | None = None,
                free: int = 10**12) -> Env:
    docker, units, events = FakeDockerClient(), FakeUnits(), Events()
    bk = backups or FakeBackups()
    # the fake backup engine reports artifact #77: give it a real catalogue row so the foreign key from update_operations holds
    await db.execute("INSERT OR IGNORE INTO backup_jobs(id,kind,trigger,status,started_at) VALUES (1,'single','pre_update','success',1)")
    await db.execute("INSERT OR IGNORE INTO backup_artifacts(id,job_id,target_id,path,size_bytes,sha256,created_at,consistency) "
                     "VALUES (77,1,'npm-data','/b/x.gz',10,'ab',1,'test')")
    sleeps: list[float] = []

    async def sleep(s: float) -> None:
        sleeps.append(s)
        clock.advance(s)

    settings = UpdateSettings(dry_run=dry_run, backup_dir=tmp / "update-backups", health_timeout_seconds=30, settle_seconds=5)
    conf = ConfirmationService(db, 120, clock)
    engine = UpdateEngine(db=db, locks=LockManager(db), audit=AuditManager(db, clock), docker=docker, units=units, confirmations=conf,
                          settings=settings, backups=bk, events=events, clock=clock, sleep=sleep, disk_free=lambda p: free)  # type: ignore[arg-type]
    return Env(engine, docker, units, events, bk, conf, db, tmp, clock, sleeps)


def pinned_unit(env: Env, uid: str = "web", *, critical: bool = False, stateful: bool = False, **item_kw: Any) -> str:
    cf = write_compose(env.root / uid, "docker-compose.yml", "web", f"acme/{uid}:1.2.3")
    env.docker.add(f"{uid}-c", uid, "web", f"acme/{uid}:1.2.3", img_id("a"), [cf], str(env.root / uid))
    env.docker.registry[f"acme/{uid}:1.2.4"] = img_id("b")
    item = InventoryItem(uid, uid.title(), f"acme/{uid}", critical=critical, stateful=stateful, **item_kw)
    env.units.add(uid, uid.title(), [(item, ItemStatus("UPDATE_AVAILABLE", "1.2.3", "1.2.4", pinned=True))])
    return cf


async def ok(env: Env, actor: Actor = ADMIN, uid: str = "web") -> Any:
    plan, token = await env.engine.request(actor, uid)
    assert token, plan.blockers
    return await env.engine.execute(actor, uid, token)


# =============================================================== dry run
async def test_dry_run_changes_nothing_and_is_recorded(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path, dry_run=True)
    cf = pinned_unit(env, stateful=True, backup_target="npm-data")
    before = Path(cf).read_text()
    res = await ok(env)
    assert res.status == "dry_run" and res.dry_run
    assert Path(cf).read_text() == before and env.docker.mutating() == [] and env.backups.runs == []
    assert not (tmp_path / "update-backups").exists()
    assert any("[dry-run] would run: docker compose" in line for line in res.log)
    op = await db.fetchone("SELECT status, dry_run FROM operations WHERE kind='update'")
    assert op == {"status": "dry_run", "dry_run": 1}


# =============================================================== happy path + rollback data (C-5)
async def test_pinned_update_edits_pulls_recreates_verifies_and_stores_rollback_data(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    cf = pinned_unit(env)
    res = await ok(env)
    assert res.status == "success", res.summary
    assert "acme/web:1.2.4" in Path(cf).read_text()
    assert [c[0] for c in env.docker.mutating()] == ["pull", "up"]
    assert env.docker.ctrs["web-c"].image_id == img_id("b")
    assert env.units.rescans == [{"web"}] and ("update", "web") in env.events.resolved
    row = await db.fetchone("SELECT * FROM update_operations")
    assert row
    assert json.loads(row["previous_image_id"]) == {"web-c": img_id("a")}
    assert json.loads(row["previous_tag"]) == {"web-c": "1.2.3"}
    assert "@sha256:" in json.loads(row["previous_digest"])["web-c"]
    bdir = Path(row["compose_backup"])
    assert "1.2.3" in next((bdir / "compose").iterdir()).read_text()                 # previous compose saved
    ev = await db.fetchone("SELECT result, event_type, user_id FROM audit_events WHERE event_type='update.execute'")
    assert ev == {"result": "ok", "event_type": "update.execute", "user_id": 10}


async def test_floating_update_has_no_file_edit(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    cf = write_compose(tmp_path / "n", "docker-compose.yml", "web", "nginx:alpine")
    env.docker.add("nginx", "n", "web", "nginx:alpine", img_id("a"), [cf], str(tmp_path / "n"))
    env.docker.registry["nginx:alpine"] = img_id("b")
    env.units.add("nginx", "Nginx", [(InventoryItem("nginx", "Nginx", "nginx"), ItemStatus("UPDATE_AVAILABLE", "alpine", "alpine"))])
    before = Path(cf).read_text()
    res = await ok(env, uid="nginx")
    assert res.status == "success" and Path(cf).read_text() == before and env.docker.ctrs["nginx"].image_id == img_id("b")


# =============================================================== confirmation, RBAC (enforced in the service)
async def test_execute_without_a_valid_confirmation_does_nothing(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env)
    _plan, token = await env.engine.request(ADMIN, "web")
    assert token
    for who, tok in ((ADMIN, "bogus"), (ADMIN2, token)):                 # unknown token / someone else's token
        with pytest.raises(ConfirmationError):
            await env.engine.execute(who, "web", tok)
    assert env.docker.mutating() == []
    res = await env.engine.execute(ADMIN, "web", token)
    assert res.status == "success"
    with pytest.raises(ConfirmationError, match="already used"):
        await env.engine.execute(ADMIN, "web", token)                    # replay


async def test_confirmation_expires(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env)
    _, token = await env.engine.request(ADMIN, "web")
    clock.advance(121)
    with pytest.raises(ConfirmationError, match="expired"):
        await env.engine.execute(ADMIN, "web", token or "")
    assert env.docker.mutating() == []


async def test_a_newer_update_after_confirmation_voids_it(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env)
    _, token = await env.engine.request(ADMIN, "web")
    env.units.units["web"] = type(env.units.units["web"])("web", "Web", "vk2", env.units.units["web"].items)    # new version key
    with pytest.raises(ConfirmationError, match="plan changed"):
        await env.engine.execute(ADMIN, "web", token or "")
    assert env.docker.mutating() == []


async def test_container_change_after_confirmation_voids_it(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env)
    _, token = await env.engine.request(ADMIN, "web")
    from dataclasses import replace
    env.docker.ctrs["web-c"] = replace(env.docker.ctrs["web-c"], image_id=img_id("c"))     # someone recreated it meanwhile
    with pytest.raises(ConfirmationError, match="plan changed"):
        await env.engine.execute(ADMIN, "web", token or "")


@pytest.mark.parametrize("who", [READER, OPERATOR])
async def test_only_admins_can_request_or_execute(db: Database, clock: FakeClock, tmp_path: Path, who: Actor) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env)
    _, token = await env.engine.request(ADMIN, "web")
    with pytest.raises(PermissionDenied):
        await env.engine.request(who, "web")
    with pytest.raises(PermissionDenied):
        await env.engine.execute(who, "web", token or "")
    assert env.docker.mutating() == []


async def test_viewing_a_plan_needs_only_view_permission_and_never_mutates(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env)
    plan = await env.engine.plan(READER, "web")
    assert plan.ok and plan.plan_hash and env.docker.mutating() == []


async def test_critical_unit_needs_super_admin_and_a_second_approver(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env, critical=True)
    with pytest.raises(PermissionDenied):
        await env.engine.request(ADMIN, "web")
    _, token = await env.engine.request(BOSS, "web")
    assert token
    with pytest.raises(ConfirmationError, match="second approver"):
        await env.engine.execute(BOSS, "web", token)
    with pytest.raises(ConfirmationError):
        await env.confirmations.approve(token, BOSS)                         # cannot approve your own
    await env.confirmations.approve(token, BOSS2)
    res = await env.engine.execute(BOSS, "web", token)
    assert res.status == "success"


# =============================================================== one at a time
async def test_only_one_update_runs_at_a_time(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env, "web")
    pinned_unit(env, "api")
    _, t1 = await env.engine.request(ADMIN, "web")
    _, t2 = await env.engine.request(ADMIN, "api")
    gate = asyncio.Event()
    entered = asyncio.Event()
    orig = env.docker.compose_pull

    async def slow_pull(ctx: Any, timeout: float = 900) -> None:
        entered.set()
        await gate.wait()
        await orig(ctx, timeout)

    env.docker.compose_pull = slow_pull                                      # type: ignore[method-assign]
    first = asyncio.create_task(env.engine.execute(ADMIN, "web", t1 or ""))
    await asyncio.wait_for(entered.wait(), timeout=10)
    with pytest.raises(Busy):
        await env.engine.execute(ADMIN, "api", t2 or "")
    gate.set()
    assert (await first).status == "success"
    assert (await env.engine.execute(ADMIN, "api", t2 or "")).status == "success"       # the refused token was not consumed


# =============================================================== failures: files restored, nothing half-done
async def test_pull_failure_restores_compose_and_never_recreates(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    cf = pinned_unit(env)
    before = Path(cf).read_text()
    env.docker.fail["pull"] = DockerError("registry unreachable")
    res = await ok(env)
    assert res.status == "failed" and "nothing was recreated" in res.summary
    assert Path(cf).read_text() == before and [c[0] for c in env.docker.mutating()] == ["pull"]
    assert ("update", "web", "error") in env.events.emitted


async def test_verify_failure_keeps_new_state_and_gives_a_recovery_plan(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env)
    env.docker.unhealthy_after_up.add("web-c")
    res = await ok(env)
    assert res.status == "failed" and "not healthy" in res.summary and res.recovery
    for needle in (img_id("a")[7:19], "cp -p", "docker logs", "NOT restored automatically"):
        assert needle in res.recovery
    stored = await db.fetchone("SELECT recovery_plan FROM update_operations")
    assert stored and "NOT restored automatically" in stored["recovery_plan"]
    assert (await db.fetchone("SELECT error_class FROM operations WHERE kind='update'"))["error_class"] == "verify"          # type: ignore[index]
    assert env.events.emitted[-1] == ("update", "web", "error")
    assert env.units.rescans == []


async def test_recreate_failure_is_reported_with_recovery(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env)
    env.docker.fail["up"] = DockerError("port is already allocated")
    res = await ok(env)
    assert res.status == "failed" and res.recovery and "recreate failed" in res.summary


async def test_compose_resolving_to_the_wrong_tag_after_edit_restores_files(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    cf = pinned_unit(env)
    before = Path(cf).read_text()
    env.docker.config_overrides[("web", "web")] = "acme/web:9.9.9"
    res = await ok(env)
    assert res.status == "failed" and "expected tag 1.2.4" in res.summary and Path(cf).read_text() == before and env.docker.mutating() == []


# =============================================================== stateful services need a verified backup
async def test_stateful_without_backup_target_is_blocked(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env, stateful=True)
    plan, token = await env.engine.request(ADMIN, "web")
    assert token is None and any("no `backup_target`" in b for b in plan.blockers)


async def test_unknown_backup_target_is_blocked_and_exemption_is_only_a_warning(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env, stateful=True, backup_target="ghost")
    plan, _ = await env.engine.request(ADMIN, "web")
    assert any("not defined" in b for b in plan.blockers)
    env2 = await build(db, clock, tmp_path / "x")
    pinned_unit(env2, stateful=True, backup_exempt=True)
    plan2, token = await env2.engine.request(ADMIN, "web")
    assert token and any("exempt" in w for w in plan2.warnings)


async def test_pre_update_backup_runs_first_is_pinned_and_recorded(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env, stateful=True, backup_target="npm-data")
    res = await ok(env)
    assert res.status == "success", res.summary
    assert env.backups.runs == [("pre_update", ["npm-data"], "pre_update")] and env.backups.pins == [(77, True)]
    assert (await db.fetchone("SELECT backup_artifact FROM update_operations"))["backup_artifact"] == 77          # type: ignore[index]
    assert "backup artifact #77" in "\n".join(res.log)


@pytest.mark.parametrize("fail_run,verify_ok", [(True, True), (False, False)])
async def test_failed_backup_aborts_before_any_change(db: Database, clock: FakeClock, tmp_path: Path, fail_run: bool, verify_ok: bool) -> None:
    env = await build(db, clock, tmp_path, backups=FakeBackups(fail_run=fail_run, verify_ok=verify_ok))
    cf = pinned_unit(env, stateful=True, backup_target="npm-data")
    before = Path(cf).read_text()
    res = await ok(env)
    assert res.status == "failed" and "nothing was changed" in res.summary
    assert Path(cf).read_text() == before and env.docker.mutating() == [] and env.backups.pins == []


async def test_release_pins_only_for_old_successful_updates(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env, stateful=True, backup_target="npm-data")
    await ok(env)
    assert await env.engine.release_pins() == 0
    clock.advance(8 * 86400)
    assert await env.engine.release_pins() == 1 and env.backups.pins[-1] == (77, False)


# =============================================================== pre-flight blockers
async def test_disk_space_blocker(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path, free=10)
    pinned_unit(env)
    plan, token = await env.engine.request(ADMIN, "web")
    assert token is None and any("free disk space" in b for b in plan.blockers)


async def test_dependency_not_running_blocks(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    cf = pinned_unit(env)
    Path(cf).write_text(Path(cf).read_text())
    orig = env.docker.compose_config

    async def with_dep(ctx: Any) -> dict[str, Any]:
        cfg = await orig(ctx)
        cfg["services"][ctx.service]["depends_on"] = {"db": {"condition": "service_healthy"}}
        return cfg

    env.docker.compose_config = with_dep                                      # type: ignore[method-assign]
    plan, _ = await env.engine.request(ADMIN, "web")
    assert any("dependency 'db' has no container" in b for b in plan.blockers)


async def test_update_policy_never_and_unknown_unit_and_no_update(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env, update_policy="never")
    assert any("policy is 'never'" in b for b in (await env.engine.plan(ADMIN, "web")).blockers)
    assert (await env.engine.plan(ADMIN, "ghost")).blockers == ["Unknown service."]
    env.units.add("idle", "Idle", [(InventoryItem("idle", "Idle", "x/y"), ItemStatus("UP_TO_DATE"))])
    assert any("No update is available" in b for b in (await env.engine.plan(ADMIN, "idle")).blockers)


async def test_major_step_limit(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env, max_major_step=1)
    env.units.units["web"] = type(env.units.units["web"])("web", "Web", "vk1", ((env.units.units["web"].items[0][0], ItemStatus("UPDATE_AVAILABLE", "1.2.3", "4.0.0", pinned=True)),))
    assert any("exceeds the allowed step" in b for b in (await env.engine.plan(ADMIN, "web")).blockers)


async def test_blocked_execute_is_recorded_not_run(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env)
    env.docker.fail["containers"] = DockerError("down")
    res = await env.engine.execute(ADMIN, "web", "unused")
    assert res.status == "blocked" and env.docker.mutating() == []
    assert (await db.fetchone("SELECT result FROM audit_events WHERE event_type='update.execute'"))["result"] == "blocked"        # type: ignore[index]


# =============================================================== C-3 / C-4
def two_project_unit(env: Env, tmp: Path, *, second_ref_new: bool = True) -> None:
    for proj in ("immich", "nextcloud"):
        cf = write_compose(tmp / proj, "docker-compose.yml", "redis", "redis:7-alpine")
        env.docker.add(f"{proj}-redis", proj, "redis", "redis:7-alpine", img_id("a" if proj == "immich" else "c"), [cf], str(tmp / proj))
    env.docker.local["redis:7-alpine"] = img_id("a")
    env.units.add("redis", "Redis", [(InventoryItem("redis", "Redis", "redis"), ItemStatus("UPDATE_AVAILABLE", "7-alpine", "7-alpine"))])


async def test_c3_each_container_is_verified_against_its_own_image(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    two_project_unit(env, tmp_path)
    env.docker.registry["redis:7-alpine"] = img_id("e")
    res = await ok(env, uid="redis")
    assert res.status == "success", res.summary                               # legacy: 2nd container failed "not running the new image" after 180 s
    assert {c.image_id for c in env.docker.ctrs.values()} == {img_id("e")}
    assert [c[0] for c in env.docker.mutating()].count("up") == 2


async def test_c3_unchanged_containers_are_not_recreated(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    two_project_unit(env, tmp_path)
    env.docker.registry["redis:7-alpine"] = img_id("c")                       # nextcloud's container already runs it
    res = await ok(env, uid="redis")
    assert res.status == "success"
    assert [c for c in env.docker.calls if c[0] == "up"] == [("up", "immich", "redis")]


async def test_c4_compose_resolving_to_a_different_tag_than_the_container_runs_is_a_blocker(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    cf = write_compose(tmp_path / "loki", "docker-compose.yml", "loki", "grafana/loki:3.7.10")
    env.docker.add("loki", "loki", "loki", "grafana/loki:latest", img_id("a"), [cf], str(tmp_path / "loki"))
    env.units.add("loki", "Loki", [(InventoryItem("loki", "Loki", "grafana/loki"), ItemStatus("UPDATE_AVAILABLE", "latest", "latest"))])
    plan, token = await env.engine.request(ADMIN, "loki")
    assert token is None and any("runs 'grafana/loki:latest'" in b for b in plan.blockers)


async def test_c4_no_new_image_is_aborted_not_failed_and_raises_no_error_alert(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    cf = write_compose(tmp_path / "n", "docker-compose.yml", "web", "nginx:alpine")
    env.docker.add("nginx", "n", "web", "nginx:alpine", img_id("a"), [cf], str(tmp_path / "n"))
    env.docker.registry["nginx:alpine"] = img_id("a")                         # pull brings the same image
    env.units.add("nginx", "Nginx", [(InventoryItem("nginx", "Nginx", "nginx"), ItemStatus("UPDATE_AVAILABLE", "alpine", "alpine"))])
    res = await ok(env, uid="nginx")
    assert res.status == "aborted" and "nothing was changed" in res.summary
    assert [c[0] for c in env.docker.mutating()] == ["pull"] and env.events.emitted == []


# =============================================================== Update All
async def test_update_all_never_includes_critical_and_stops_at_first_failure(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env, "alpha")
    pinned_unit(env, "bravo")
    pinned_unit(env, "core", critical=True)
    plans, skipped, token = await env.engine.request_all(ADMIN)
    assert skipped == ["Core"] and {p.unit_id for p in plans} == {"alpha", "bravo"} and token
    env.docker.fail["up"] = DockerError("boom")
    results = await env.engine.update_all(ADMIN, token)
    assert [r.unit_id for r in results] == ["alpha"] and results[0].status == "failed"        # bravo was never attempted
    assert all(c[1] != "core" for c in env.docker.calls if c[0] in ("pull", "up"))


async def test_update_all_token_is_single_use_and_bound_to_the_plan(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env, "alpha")
    _, _, token = await env.engine.request_all(ADMIN)
    results = await env.engine.update_all(ADMIN, token or "")
    assert [r.status for r in results] == ["success"]
    with pytest.raises(ConfirmationError):
        await env.engine.update_all(ADMIN, token or "")


async def test_update_all_requires_execute_permission(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env, "alpha")
    with pytest.raises(PermissionDenied):
        await env.engine.request_all(OPERATOR)
    with pytest.raises(PermissionDenied):
        await env.engine.update_all(OPERATOR, "x")


# =============================================================== crash recovery & pull-only
async def test_recover_marks_running_updates_interrupted(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    await db.execute("INSERT INTO operations(kind,target,status,started_at) VALUES ('update','web','running',1)")
    await db.execute("INSERT INTO operations(kind,target,status,started_at) VALUES ('backup','x','running',1)")
    assert await env.engine.recover() == 1
    rows = {r["kind"]: r["status"] for r in await db.fetchall("SELECT kind, status FROM operations")}
    assert rows == {"update": "interrupted", "backup": "running"}


async def test_base_image_is_pull_only(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    env.docker.local["alpine:3.20"] = img_id("a")
    env.docker.registry["alpine:3.20"] = img_id("b")
    env.units.add("alpine", "Alpine", [(InventoryItem("alpine", "Alpine", "alpine:3.20", kind="base_image"), ItemStatus("UPDATE_AVAILABLE", "3.20", "3.20"))])
    res = await ok(env, uid="alpine")
    assert res.status == "success" and env.docker.mutating() == [("pull_image", "alpine:3.20")]


async def test_secrets_in_errors_do_not_reach_the_log_or_database(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path)
    pinned_unit(env)
    env.docker.fail["pull"] = DockerError("unauthorized password=hunter2hunter2 token=abcdefghijklmnop1234")
    res = await ok(env)
    blob = json.dumps([res.summary, list(res.log), await db.fetchall("SELECT * FROM operations"), await db.fetchall("SELECT * FROM audit_events")], default=str)
    assert "hunter2hunter2" not in blob and "abcdefghijklmnop1234" not in blob
