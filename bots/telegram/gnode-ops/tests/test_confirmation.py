from __future__ import annotations

import pytest

from app.core.exceptions import ConfirmationError, PermissionDenied
from app.core.permissions import Actor, Role
from app.infrastructure.database.db import Database
from app.services.confirmation import ConfirmationService, plan_hash
from tests.conftest import FakeClock

ADMIN = Actor(10, Role.ADMIN)
OTHER = Actor(11, Role.ADMIN)
BOSS = Actor(1, Role.SUPER_ADMIN)
BOSS2 = Actor(2, Role.SUPER_ADMIN)


@pytest.fixture
def svc(db: Database, clock: FakeClock) -> ConfirmationService:
    return ConfirmationService(db, ttl_seconds=120, clock=clock)


async def test_happy_path_returns_params(svc: ConfirmationService) -> None:
    h = plan_hash({"a": 1})
    t = await svc.create(ADMIN, "update", "grafana", h, params={"vk": "abc"})
    c = await svc.consume(t, ADMIN, "update", "grafana", h)
    assert c.params == {"vk": "abc"}


async def test_single_use_replay_rejected(svc: ConfirmationService) -> None:
    h = plan_hash(1)
    t = await svc.create(ADMIN, "update", "x", h)
    await svc.consume(t, ADMIN, "update", "x", h)
    with pytest.raises(ConfirmationError, match="already used"):
        await svc.consume(t, ADMIN, "update", "x", h)


async def test_bound_to_user(svc: ConfirmationService) -> None:
    h = plan_hash(1)
    t = await svc.create(ADMIN, "update", "x", h)
    with pytest.raises(ConfirmationError, match="another user"):
        await svc.consume(t, OTHER, "update", "x", h)
    await svc.consume(t, ADMIN, "update", "x", h)  # the rightful user still can


@pytest.mark.parametrize("op,target", [("restart", "x"), ("update", "y")])
async def test_bound_to_operation_and_target(svc: ConfirmationService, op: str, target: str) -> None:
    h = plan_hash(1)
    t = await svc.create(ADMIN, "update", "x", h)
    with pytest.raises(ConfirmationError, match="different operation"):
        await svc.consume(t, ADMIN, op, target, h)


async def test_expires(svc: ConfirmationService, clock: FakeClock) -> None:
    h = plan_hash(1)
    t = await svc.create(ADMIN, "update", "x", h)
    clock.advance(121)
    with pytest.raises(ConfirmationError, match="expired"):
        await svc.consume(t, ADMIN, "update", "x", h)


async def test_plan_change_invalidates_permanently(svc: ConfirmationService) -> None:
    t = await svc.create(ADMIN, "update", "x", plan_hash({"v": 1}))
    with pytest.raises(ConfirmationError, match="plan changed"):
        await svc.consume(t, ADMIN, "update", "x", plan_hash({"v": 2}))
    with pytest.raises(ConfirmationError, match="already used"):   # even if the plan flips back
        await svc.consume(t, ADMIN, "update", "x", plan_hash({"v": 1}))


async def test_concurrent_double_tap_only_one_wins(svc: ConfirmationService) -> None:
    import asyncio
    h = plan_hash(1)
    t = await svc.create(ADMIN, "update", "x", h)
    res = await asyncio.gather(*[svc.consume(t, ADMIN, "update", "x", h) for _ in range(5)], return_exceptions=True)
    assert sum(1 for r in res if not isinstance(r, Exception)) == 1


async def test_unknown_token_and_cancel(svc: ConfirmationService) -> None:
    with pytest.raises(ConfirmationError, match="unknown"):
        await svc.consume("nope", ADMIN, "update", "x", "h")
    h = plan_hash(1)
    t = await svc.create(ADMIN, "update", "x", h)
    await svc.cancel(t, ADMIN)
    with pytest.raises(ConfirmationError, match="already used"):
        await svc.consume(t, ADMIN, "update", "x", h)


async def test_second_approver_required(svc: ConfirmationService) -> None:
    h = plan_hash(1)
    t = await svc.create(BOSS, "restore", "db", h, requires_second=True)
    with pytest.raises(ConfirmationError, match="second approver"):
        await svc.consume(t, BOSS, "restore", "db", h)
    with pytest.raises(ConfirmationError, match="different user"):
        await svc.approve(t, BOSS)                         # self-approval refused
    with pytest.raises(PermissionDenied):
        await svc.approve(t, ADMIN)                        # approver needs CRITICAL_AUTHORIZE
    await svc.approve(t, BOSS2)
    await svc.consume(t, BOSS, "restore", "db", h)
