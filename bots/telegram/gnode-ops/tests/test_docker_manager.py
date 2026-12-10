from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from app.core.exceptions import Busy, ConfirmationError, NotFound, PermissionDenied, ValidationError
from app.core.permissions import Actor, Role
from app.infrastructure.database.db import Database
from app.infrastructure.database.locks import LockManager
from app.services.audit_manager.service import AuditManager
from app.services.confirmation import ConfirmationService
from app.services.docker_manager import DockerManager
from tests.conftest import FakeClock
from tests.update_helpers import FakeDockerClient, img_id

ADMIN, ADMIN2 = Actor(10, Role.ADMIN, "a"), Actor(11, Role.ADMIN, "a2")
BOSS, BOSS2 = Actor(1, Role.SUPER_ADMIN, "b"), Actor(2, Role.SUPER_ADMIN, "b2")
OPERATOR, READER = Actor(20, Role.OPERATOR, "o"), Actor(30, Role.READ_ONLY, "r")


async def make(db: Database, clock: FakeClock, tmp: Path) -> tuple[DockerManager, FakeDockerClient, ConfirmationService]:
    d = FakeDockerClient()
    for n in ("web", "db", "gnode-ops"):
        d.add(n, "p", n, f"x/{n}:1", img_id("a"), [], str(tmp))

    async def sleep(s: float) -> None:
        clock.advance(s)

    conf = ConfirmationService(db, 120, clock)
    dm = DockerManager(docker=d, db=db, locks=LockManager(db), audit=AuditManager(db, clock), confirmations=conf,
                       is_critical=lambda c: c.name == "db", protected=frozenset({"gnode-ops"}), clock=clock, sleep=sleep, settle_timeout=10)
    return dm, d, conf


async def test_viewing_and_logs_are_permissioned_and_redacted(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, d, _ = await make(db, clock, tmp_path)
    d.log_text = "ok\nTOKEN=abcdefghijklmnop1234\n"
    assert [c.name for c in await dm.list(READER)] == ["db", "gnode-ops", "web"]
    with pytest.raises(PermissionDenied):  # rc2: logs are operator+, read_only no longer has LOGS_VIEW
        await dm.logs(READER, "web")
    assert "abcdefghijklmnop1234" not in await dm.logs(Actor(11, Role.OPERATOR), "web")
    with pytest.raises(NotFound):
        await dm.get(READER, "ghost")


async def test_admin_restart_needs_a_confirmation_and_is_audited(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, d, _ = await make(db, clock, tmp_path)
    plan, token = await dm.request(ADMIN, "web", "restart")
    assert not plan.critical
    res = await dm.execute(ADMIN, "web", "restart", token)
    assert res.ok and ("action", "restart", "web") in d.calls
    ev = await db.fetchone("SELECT result, user_id FROM audit_events WHERE event_type='docker.restart'")
    assert ev == {"result": "ok", "user_id": 10}
    with pytest.raises(ConfirmationError, match="already used"):
        await dm.execute(ADMIN, "web", "restart", token)


async def test_confirmation_is_bound_to_user_verb_and_container(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, d, _ = await make(db, clock, tmp_path)
    _, token = await dm.request(ADMIN, "web", "restart")
    for who, name, action in ((ADMIN2, "web", "restart"), (ADMIN, "web", "stop"), (ADMIN, "db", "restart")):
        with pytest.raises((ConfirmationError, PermissionDenied)):
            await dm.execute(who, name, action, token)
    assert [c for c in d.calls if c[0] == "action"] == []


async def test_container_recreated_after_confirmation_voids_it(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, d, _ = await make(db, clock, tmp_path)
    _, token = await dm.request(ADMIN, "web", "restart")
    d.ctrs["web"] = replace(d.ctrs["web"], image_id=img_id("z"))
    with pytest.raises(ConfirmationError, match="plan changed"):
        await dm.execute(ADMIN, "web", "restart", token)


async def test_expired_confirmation(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, _, _ = await make(db, clock, tmp_path)
    _, token = await dm.request(ADMIN, "web", "restart")
    clock.advance(121)
    with pytest.raises(ConfirmationError, match="expired"):
        await dm.execute(ADMIN, "web", "restart", token)


@pytest.mark.parametrize("who", [READER])
async def test_read_only_cannot_request_or_execute(db: Database, clock: FakeClock, tmp_path: Path, who: Actor) -> None:
    dm, _d, _ = await make(db, clock, tmp_path)
    _, token = await dm.request(ADMIN, "web", "restart")
    with pytest.raises(PermissionDenied):
        await dm.request(who, "web", "restart")
    with pytest.raises(PermissionDenied):
        await dm.execute(who, "web", "restart", token)


async def test_operator_can_only_request_and_needs_an_authorizer(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, _d, conf = await make(db, clock, tmp_path)
    _, token = await dm.request(OPERATOR, "web", "restart")
    with pytest.raises(ConfirmationError, match="second approver"):
        await dm.execute(OPERATOR, "web", "restart", token)
    with pytest.raises(PermissionDenied):
        await conf.approve(token, ADMIN)                                   # admins do not hold CRITICAL_AUTHORIZE
    await conf.approve(token, BOSS)
    assert (await dm.execute(OPERATOR, "web", "restart", token)).ok


async def test_critical_container_needs_super_admin_and_a_second_approver(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, d, conf = await make(db, clock, tmp_path)
    with pytest.raises(PermissionDenied):
        await dm.request(ADMIN, "db", "stop")
    plan, token = await dm.request(BOSS, "db", "stop")
    assert plan.critical and plan.requires_second
    with pytest.raises(ConfirmationError, match="second approver"):
        await dm.execute(BOSS, "db", "stop", token)
    await conf.approve(token, BOSS2)
    res = await dm.execute(BOSS, "db", "stop", token)
    assert res.ok and "stopped" in res.detail and not d.ctrs["db"].running


async def test_only_start_stop_restart_exist(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, _d, _ = await make(db, clock, tmp_path)
    for bad in ("rm", "exec", "kill", "prune", "restart; id", ""):
        with pytest.raises(ValidationError):
            await dm.request(ADMIN, "web", bad)
    for name in ("a b", "$(id)", "../x", ""):
        with pytest.raises(ValidationError):
            await dm.request(ADMIN, name, "restart")
    assert not any(hasattr(dm, n) for n in ("exec", "run", "remove", "prune", "shell", "ssh"))


async def test_the_bot_cannot_control_itself(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, _, _ = await make(db, clock, tmp_path)
    with pytest.raises(ValidationError, match="protected"):
        await dm.request(BOSS, "gnode-ops", "stop")


async def test_blocked_while_an_update_runs(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, d, _ = await make(db, clock, tmp_path)
    _, token = await dm.request(ADMIN, "web", "restart")
    await LockManager(db).acquire("update", ttl=600, owner="engine")
    with pytest.raises(Busy):
        await dm.execute(ADMIN, "web", "restart", token)
    assert [c for c in d.calls if c[0] == "action"] == []


async def test_a_failed_or_ineffective_action_is_reported_not_claimed(db: Database, clock: FakeClock, tmp_path: Path) -> None:
    dm, d, _ = await make(db, clock, tmp_path)
    d.action_noop = True                                                   # docker says OK but the container stays running
    _, token = await dm.request(ADMIN, "web", "stop")
    res = await dm.execute(ADMIN, "web", "stop", token)
    assert not res.ok and "not in the expected state" in res.detail
    assert (await db.fetchone("SELECT status FROM operations WHERE kind='docker'"))["status"] == "failed"      # type: ignore[index]
    assert (await db.fetchone("SELECT result FROM audit_events WHERE event_type='docker.stop'"))["result"] == "failed"      # type: ignore[index]
