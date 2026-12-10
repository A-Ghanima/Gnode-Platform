"""Roles, permissions and the Actor that carries them.

Permission checks live in the *services* (`require(actor, perm)`), not in keyboards: a hidden button is a UX nicety,
never a control.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum, StrEnum

from app.core.exceptions import PermissionDenied


class Role(StrEnum):
    READ_ONLY = "read_only"
    OPERATOR = "operator"
    ADMIN = "admin"
    SUPER_ADMIN = "super_admin"

    @property
    def rank(self) -> int:
        return _RANK[self]


_RANK = {Role.READ_ONLY: 10, Role.OPERATOR: 20, Role.ADMIN: 30, Role.SUPER_ADMIN: 40}


class Permission(StrEnum):
    STATUS_VIEW = "status.view"
    LOGS_VIEW = "logs.view"
    HISTORY_VIEW = "history.view"
    DOCKER_VIEW = "docker.view"
    DOCKER_REQUEST = "docker.request"        # ask for a service operation; an Admin must approve
    DOCKER_CONTROL = "docker.control"        # start / stop / restart
    DOCKER_CONTROL_CRITICAL = "docker.control_critical"
    BACKUP_VIEW = "backup.view"
    BACKUP_RUN = "backup.run"
    BACKUP_VERIFY = "backup.verify"
    BACKUP_CONFIG = "backup.config"
    BACKUP_RESTORE_PLAN = "backup.restore_plan"
    UPDATE_VIEW = "update.view"
    UPDATE_CHECK = "update.check"
    UPDATE_EXECUTE = "update.execute"
    UPDATE_CRITICAL = "update.critical"
    DIAGNOSTICS_RUN = "diagnostics.run"
    ALERTS_VIEW = "alerts.view"
    ALERTS_MANAGE = "alerts.manage"
    USER_VIEW = "user.view"
    USER_MANAGE = "user.manage"
    PERMISSION_MANAGE = "permission.manage"
    SECURITY_CHANGE = "security.change"
    CRITICAL_AUTHORIZE = "critical.authorize"  # second-approver for high-risk operations
    SETTINGS_VIEW = "settings.view"
    SETTINGS_CHANGE = "settings.change"
    AUDIT_VIEW = "audit.view"


_P = Permission
# LOGS_VIEW is deliberately NOT read-only: container logs routinely contain secrets that redaction
# cannot guarantee to catch, so log access starts at operator.
_READ = frozenset({_P.STATUS_VIEW, _P.HISTORY_VIEW, _P.DOCKER_VIEW, _P.BACKUP_VIEW, _P.UPDATE_VIEW,
                   _P.ALERTS_VIEW, _P.SETTINGS_VIEW})
_OPERATOR = _READ | {_P.LOGS_VIEW, _P.BACKUP_RUN, _P.BACKUP_VERIFY, _P.BACKUP_RESTORE_PLAN, _P.DIAGNOSTICS_RUN,
                     _P.DOCKER_REQUEST, _P.UPDATE_CHECK}
_ADMIN = _OPERATOR | {_P.DOCKER_CONTROL, _P.UPDATE_EXECUTE, _P.BACKUP_CONFIG, _P.ALERTS_MANAGE, _P.AUDIT_VIEW,
                      _P.USER_VIEW, _P.SETTINGS_CHANGE}
_SUPER = _ADMIN | {_P.USER_MANAGE, _P.PERMISSION_MANAGE, _P.SECURITY_CHANGE, _P.CRITICAL_AUTHORIZE,
                   _P.DOCKER_CONTROL_CRITICAL, _P.UPDATE_CRITICAL}

ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.READ_ONLY: _READ,
    Role.OPERATOR: frozenset(_OPERATOR),
    Role.ADMIN: frozenset(_ADMIN),
    Role.SUPER_ADMIN: frozenset(_SUPER),
}


class Origin(IntEnum):
    TELEGRAM = 1
    SYSTEM = 2          # scheduler, recovery, startup tasks


@dataclass(frozen=True)
class Actor:
    user_id: int
    role: Role
    username: str = ""
    origin: Origin = Origin.TELEGRAM

    @classmethod
    def system(cls, name: str = "system") -> Actor:
        """Internal actor for scheduled work. user_id 0 never matches a Telegram account."""
        return cls(0, Role.SUPER_ADMIN, name, Origin.SYSTEM)

    @property
    def is_system(self) -> bool:
        return self.origin is Origin.SYSTEM

    def has(self, perm: Permission) -> bool:
        return perm in ROLE_PERMISSIONS[self.role]

    def label(self) -> str:
        return f"{self.user_id}" if not self.username else f"{self.user_id}(@{self.username})"


def require(actor: Actor, perm: Permission) -> None:
    if not actor.has(perm):
        raise PermissionDenied(f"role {actor.role.value} lacks permission {perm.value}")


def role_at_least(actor: Actor, role: Role) -> bool:
    return actor.role.rank >= role.rank
