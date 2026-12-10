from __future__ import annotations

import json

import pytest

from app.core.exceptions import PermissionDenied, ValidationError
from app.core.permissions import Actor, Role
from app.infrastructure.database.db import Database
from app.services.audit_manager.service import AuditManager
from app.services.user_manager.service import MAX_PENDING, UserManager

TG = "123456789:" + "B" * 35


async def make(db: Database) -> tuple[UserManager, AuditManager]:
    audit = AuditManager(db)
    um = UserManager(db, audit, bootstrap_ids=[1])
    await um.sync_roles()
    await um.ensure_bootstrap()
    return um, audit


async def test_audit_redacts_secrets_everywhere(db: Database) -> None:
    audit = AuditManager(db)
    await audit.record(Actor(5, Role.ADMIN), "x.y", f"svc token={TG}", previous="password=abc123456",
                       requested="url mysql://u:pw123456@h/db", failure_reason=f"failed {TG}",
                       details={"password": "p", "nested": {"note": f"k {TG}"}})
    row = (await audit.recent(1))[0]
    blob = json.dumps(row)
    assert TG not in blob and "abc123456" not in blob and "pw123456" not in blob and '"p"' not in row["details"]
    assert row["role"] == "admin" and row["user_id"] == 5


async def test_audit_rejects_unknown_result(db: Database) -> None:
    with pytest.raises(ValueError):
        await AuditManager(db).record(1, "x", result="weird")


async def test_bootstrap_super_admin_and_roles_synced(db: Database) -> None:
    um, _ = await make(db)
    actor = await um.resolve(1)
    assert actor and actor.role is Role.SUPER_ADMIN
    assert (await db.fetchone("SELECT COUNT(*) AS n FROM roles"))["n"] == 4  # type: ignore[index]


async def test_unknown_and_pending_and_blocked_users_get_no_actor(db: Database) -> None:
    um, _ = await make(db)
    assert await um.resolve(999) is None
    assert await um.register_pending(999, "bob", "Bob") == "new"
    assert await um.register_pending(999) == "exists"
    assert await um.resolve(999) is None          # pending is not access
    boss = Actor(1, Role.SUPER_ADMIN)
    await um.approve(boss, 999, Role.OPERATOR)
    assert (await um.resolve(999)).role is Role.OPERATOR  # type: ignore[union-attr]
    await um.block(boss, 999)
    assert await um.resolve(999) is None


async def test_pending_table_cannot_be_flooded(db: Database) -> None:
    um, _ = await make(db)
    results = [await um.register_pending(10_000 + i) for i in range(MAX_PENDING + 5)]
    assert results.count("new") == MAX_PENDING and results[-1] == "full"


async def test_role_escalation_blocked(db: Database) -> None:
    um, _ = await make(db)
    boss = Actor(1, Role.SUPER_ADMIN)
    await um.register_pending(50)
    await um.approve(boss, 50, Role.ADMIN)
    admin = Actor(50, Role.ADMIN)
    await um.register_pending(60)
    for fn in (lambda: um.approve(admin, 60), lambda: um.set_role(admin, 60, Role.SUPER_ADMIN), lambda: um.block(admin, 1),
               lambda: um.list_users(Actor(60, Role.READ_ONLY))):
        with pytest.raises(PermissionDenied):
            await fn()


async def test_cannot_change_self_bootstrap_or_last_super_admin(db: Database) -> None:
    um, _ = await make(db)
    boss = Actor(1, Role.SUPER_ADMIN)
    with pytest.raises(ValidationError, match="your own"):
        await um.set_role(boss, 1, Role.ADMIN)
    await um.register_pending(2)
    await um.approve(boss, 2, Role.SUPER_ADMIN)
    second = Actor(2, Role.SUPER_ADMIN)
    with pytest.raises(ValidationError, match="SUPER_ADMIN_IDS"):
        await um.set_role(second, 1, Role.ADMIN)          # bootstrap admin is env-controlled
    await um.set_role(boss, 2, Role.ADMIN)               # fine: another super admin remains (id 1)
    await db.execute("UPDATE users SET is_bootstrap=0 WHERE telegram_id=1")
    with pytest.raises(ValidationError, match="last super admin"):
        await um.set_role(Actor(2, Role.SUPER_ADMIN), 1, Role.ADMIN)


async def test_every_user_change_is_audited(db: Database) -> None:
    um, audit = await make(db)
    boss = Actor(1, Role.SUPER_ADMIN)
    await um.register_pending(7)
    await um.approve(boss, 7, Role.READ_ONLY)
    await um.set_role(boss, 7, Role.OPERATOR)
    types = [r["event_type"] for r in await audit.recent(10)]
    assert {"user.approve", "user.set_role", "user.access_requested"} <= set(types)
