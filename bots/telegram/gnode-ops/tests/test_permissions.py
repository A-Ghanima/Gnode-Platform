from __future__ import annotations

import pytest

from app.core.exceptions import PermissionDenied
from app.core.permissions import ROLE_PERMISSIONS, Actor, Permission, Role, require


def test_roles_are_strictly_cumulative() -> None:
    order = [Role.READ_ONLY, Role.OPERATOR, Role.ADMIN, Role.SUPER_ADMIN]
    for lower, higher in zip(order, order[1:], strict=False):
        assert ROLE_PERMISSIONS[lower] < ROLE_PERMISSIONS[higher]


@pytest.mark.parametrize("perm", [Permission.DOCKER_CONTROL, Permission.UPDATE_EXECUTE, Permission.BACKUP_RUN,
                                  Permission.USER_MANAGE, Permission.CRITICAL_AUTHORIZE, Permission.SECURITY_CHANGE])
def test_read_only_cannot_do_anything_mutating(perm: Permission) -> None:
    with pytest.raises(PermissionDenied):
        require(Actor(1, Role.READ_ONLY), perm)


def test_operator_can_backup_and_diagnose_but_not_control_or_update() -> None:
    a = Actor(1, Role.OPERATOR)
    for p in (Permission.BACKUP_RUN, Permission.DIAGNOSTICS_RUN, Permission.DOCKER_REQUEST):
        require(a, p)
    for p in (Permission.DOCKER_CONTROL, Permission.UPDATE_EXECUTE, Permission.BACKUP_CONFIG):
        with pytest.raises(PermissionDenied):
            require(a, p)


def test_admin_cannot_manage_users_or_authorize_critical() -> None:
    a = Actor(1, Role.ADMIN)
    require(a, Permission.UPDATE_EXECUTE)
    for p in (Permission.USER_MANAGE, Permission.PERMISSION_MANAGE, Permission.CRITICAL_AUTHORIZE, Permission.UPDATE_CRITICAL):
        with pytest.raises(PermissionDenied):
            require(a, p)


def test_super_admin_has_every_permission() -> None:
    assert ROLE_PERMISSIONS[Role.SUPER_ADMIN] == frozenset(Permission)


def test_system_actor_never_collides_with_telegram_ids() -> None:
    s = Actor.system()
    assert s.user_id == 0 and s.is_system
