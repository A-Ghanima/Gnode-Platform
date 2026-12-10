"""Users, roles and approval workflow. Telegram numeric id is the only identity (never the username)."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Iterable
from typing import Any, cast

from app.core.exceptions import NotFound, ValidationError
from app.core.permissions import ROLE_PERMISSIONS, Actor, Permission, Role, require
from app.infrastructure.database.db import Database, Row
from app.services.audit_manager.service import AuditManager

log = logging.getLogger("users")

MAX_PENDING = 20  # bound on unknown users that may be recorded (prevents table flooding)


class UserManager:
    def __init__(
        self,
        db: Database,
        audit: AuditManager,
        bootstrap_ids: Iterable[int],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db = db
        self.audit = audit
        self.bootstrap_ids = tuple(bootstrap_ids)
        self.clock = clock

    # ------------------------------------------------------------------ start-up
    async def sync_roles(self) -> None:
        """Mirror the in-code role/permission matrix into the tables (authoritative source stays the code)."""
        def fn(c: sqlite3.Connection) -> None:
            for role in Role:
                c.execute("INSERT INTO roles(name, rank) VALUES (?,?) ON CONFLICT(name) DO UPDATE SET rank=excluded.rank",
                          (role.value, role.rank))
            for perm in Permission:
                c.execute("INSERT OR IGNORE INTO permissions(name) VALUES (?)", (perm.value,))
            c.execute("DELETE FROM role_permissions")
            for role, perms in ROLE_PERMISSIONS.items():
                c.executemany("INSERT INTO role_permissions(role, permission) VALUES (?,?)",
                              [(role.value, p.value) for p in perms])
        await self.db.tx(fn)

    async def ensure_bootstrap(self) -> None:
        """Super admins listed in SUPER_ADMIN_IDS are re-asserted at every start (recovery path if roles get
        damaged). A formerly-bootstrap super admin who is no longer listed is REVOKED (demoted and blocked):
        removing someone from the environment is the documented way to remove their access, so it must work.
        An empty bootstrap list revokes nobody (config requires ids; an empty list here is a wiring bug and
        must not lock everyone out)."""
        if not self.bootstrap_ids:
            log.warning("ensure_bootstrap called with no bootstrap ids; revoking nobody")
            return
        now = self.clock()
        revoked: list[int] = []

        def fn(c: sqlite3.Connection) -> None:
            marks = ",".join("?" * len(self.bootstrap_ids))
            rows = c.execute(
                f"SELECT telegram_id FROM users WHERE is_bootstrap=1 AND telegram_id NOT IN ({marks})",  # nosec B608
                self.bootstrap_ids,
            ).fetchall()
            revoked.extend(int(r["telegram_id"]) for r in rows)
            if revoked:
                c.execute(
                    f"UPDATE users SET is_bootstrap=0, role='read_only', status='blocked' "  # nosec B608
                    f"WHERE is_bootstrap=1 AND telegram_id NOT IN ({marks})",
                    self.bootstrap_ids,
                )
            for uid in self.bootstrap_ids:
                c.execute(
                    "INSERT INTO users(telegram_id, role, status, is_bootstrap, created_at) VALUES (?, 'super_admin', 'active', 1, ?) "
                    "ON CONFLICT(telegram_id) DO UPDATE SET role='super_admin', status='active', is_bootstrap=1",
                    (uid, now),
                )

        await self.db.tx(fn)
        for uid in revoked:
            log.warning("bootstrap super admin %s removed from SUPER_ADMIN_IDS; demoted and blocked", uid)
            await self.audit.record(0, "user.bootstrap_revoked", str(uid), previous="super_admin/active",
                                    requested="read_only/blocked", result="blocked")

    # ------------------------------------------------------------------ lookup
    async def get(self, telegram_id: int) -> Row | None:
        return await self.db.fetchone("SELECT * FROM users WHERE telegram_id=?", (telegram_id,))

    async def resolve(self, telegram_id: int, username: str = "", display_name: str = "") -> Actor | None:
        """Return an Actor for an *active* user, else None. Never creates users."""
        row = await self.get(telegram_id)
        if not row or row["status"] != "active":
            return None
        await self.db.execute(
            "UPDATE users SET last_seen=?, username=COALESCE(NULLIF(?, ''), username), "
            "display_name=COALESCE(NULLIF(?, ''), display_name) WHERE telegram_id=?",
            (self.clock(), username, display_name, telegram_id),
        )
        return Actor(telegram_id, Role(row["role"]), username or row["username"])

    async def register_pending(self, telegram_id: int, username: str = "", display_name: str = "") -> str:
        """Record an unknown private-chat user as pending. Returns 'new', 'exists' or 'full'.
        The cap check and the insert are one transaction, and 'new' is only returned (and audited)
        when a row was actually inserted."""
        def fn(c: sqlite3.Connection) -> str:
            if c.execute("SELECT 1 FROM users WHERE telegram_id=?", (telegram_id,)).fetchone():
                return "exists"
            n = c.execute("SELECT COUNT(*) AS n FROM users WHERE status='pending'").fetchone()["n"]
            if n >= MAX_PENDING:
                return "full"
            cur = c.execute(
                "INSERT OR IGNORE INTO users(telegram_id, username, display_name, role, status, created_at) "
                "VALUES (?,?,?,'read_only','pending',?)",
                (telegram_id, username, display_name, self.clock()),
            )
            return "new" if cur.rowcount == 1 else "exists"

        result = await self.db.tx(fn)
        if result == "new":
            await self.audit.record(telegram_id, "user.access_requested", str(telegram_id), result="info")
        return result

    async def list_users(self, actor: Actor, status: str | None = None) -> list[Row]:
        require(actor, Permission.USER_VIEW)
        if status:
            return await self.db.fetchall("SELECT * FROM users WHERE status=? ORDER BY created_at", (status,))
        # pending first: an access request must never be buried below active/blocked users in a truncated list
        return await self.db.fetchall(
            "SELECT * FROM users ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'active' THEN 1 ELSE 2 END, role, created_at")

    # ------------------------------------------------------------------ mutations
    async def _target(self, target_id: int) -> Row:
        row = await self.get(target_id)
        if not row:
            raise NotFound(f"user {target_id} not found")
        return row

    async def _active_super_admins(self, excluding: int | None = None) -> int:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM users WHERE role='super_admin' AND status='active' AND telegram_id != ?",
            (excluding if excluding is not None else -1,),
        )
        return int(row["n"]) if row else 0

    def _guard(self, actor: Actor, target: Row) -> None:
        if target["telegram_id"] == actor.user_id:
            raise ValidationError("you cannot change your own role or status")
        if target["is_bootstrap"]:
            raise ValidationError("this super admin is defined by SUPER_ADMIN_IDS; change the environment, not the bot")

    @staticmethod
    def _row(c: sqlite3.Connection, target_id: int) -> Row:
        row = c.execute("SELECT * FROM users WHERE telegram_id=?", (target_id,)).fetchone()
        if not row:
            raise NotFound(f"user {target_id} not found")
        return cast(Row, dict(row))

    @staticmethod
    def _other_active_supers(c: sqlite3.Connection, excluding: int) -> int:
        return int(c.execute(
            "SELECT COUNT(*) AS n FROM users WHERE role='super_admin' AND status='active' AND telegram_id != ?",
            (excluding,)).fetchone()["n"])

    async def set_role(self, actor: Actor, target_id: int, role: Role) -> None:
        """Check-and-update in one transaction: the last-super-admin guard cannot be raced."""
        require(actor, Permission.USER_MANAGE)
        previous: list[str] = []

        def fn(c: sqlite3.Connection) -> None:
            target = self._row(c, target_id)
            self._guard(actor, target)
            if target["status"] != "active":
                raise ValidationError("approve the user first")
            if target["role"] == "super_admin" and role is not Role.SUPER_ADMIN and self._other_active_supers(c, target_id) == 0:
                raise ValidationError("cannot demote the last super admin")
            previous.append(str(target["role"]))
            c.execute("UPDATE users SET role=? WHERE telegram_id=? AND status='active'", (role.value, target_id))

        await self.db.tx(fn)
        await self.audit.record(actor, "user.set_role", str(target_id), previous=previous[0], requested=role.value)

    async def approve(self, actor: Actor, target_id: int, role: Role = Role.READ_ONLY) -> None:
        """Only a *pending* user can be approved. A stale/forged approve on an active, blocked or
        bootstrap user must change nothing (it previously reset them to read_only / unblocked them)."""
        require(actor, Permission.USER_MANAGE)
        previous: list[str] = []

        def fn(c: sqlite3.Connection) -> None:
            target = self._row(c, target_id)
            self._guard(actor, target)
            if target["status"] != "pending":
                raise ValidationError(f"user is {target['status']}, not pending; approve only applies to access requests")
            previous.append(f"{target['status']}/{target['role']}")
            cur = c.execute(
                "UPDATE users SET status='active', role=?, created_by=? WHERE telegram_id=? AND status='pending'",
                (role.value, actor.user_id, target_id))
            if cur.rowcount != 1:
                raise ValidationError("user is no longer pending")

        await self.db.tx(fn)
        await self.audit.record(actor, "user.approve", str(target_id), previous=previous[0],
                                requested=f"active/{role.value}")

    async def block(self, actor: Actor, target_id: int) -> None:
        require(actor, Permission.USER_MANAGE)
        previous: list[str] = []

        def fn(c: sqlite3.Connection) -> None:
            target = self._row(c, target_id)
            self._guard(actor, target)
            if target["status"] == "blocked":
                raise ValidationError("user is already blocked")
            if target["role"] == "super_admin" and target["status"] == "active" and self._other_active_supers(c, target_id) == 0:
                raise ValidationError("cannot block the last super admin")
            previous.append(str(target["status"]))
            c.execute("UPDATE users SET status='blocked' WHERE telegram_id=? AND status != 'blocked'", (target_id,))

        await self.db.tx(fn)
        await self.audit.record(actor, "user.block", str(target_id), previous=previous[0], requested="blocked")

    async def unblock(self, actor: Actor, target_id: int) -> None:
        """Only a *blocked* user can be unblocked (to pending, never straight to active). A stale
        unblock on an active admin previously demoted them to pending."""
        require(actor, Permission.USER_MANAGE)
        previous: list[str] = []

        def fn(c: sqlite3.Connection) -> None:
            target = self._row(c, target_id)
            self._guard(actor, target)
            if target["status"] != "blocked":
                raise ValidationError(f"user is {target['status']}, not blocked")
            previous.append(str(target["status"]))
            cur = c.execute("UPDATE users SET status='pending' WHERE telegram_id=? AND status='blocked'", (target_id,))
            if cur.rowcount != 1:
                raise ValidationError("user is no longer blocked")

        await self.db.tx(fn)
        await self.audit.record(actor, "user.unblock", str(target_id), previous=previous[0], requested="pending")

    async def set_language(self, user_id: int, lang: str) -> None:
        if lang not in ("en", "ar"):
            raise ValidationError("unsupported language")
        await self.db.execute("UPDATE users SET language=? WHERE telegram_id=?", (lang, user_id))

    async def language_of(self, user_id: int, default: str = "en") -> str:
        row = await self.get(user_id)
        return str(row["language"]) if row else default

    # ------------------------------------------------------------------ per-user settings
    async def get_setting(self, user_id: int, key: str, default: str | None = None) -> str | None:
        row = await self.db.fetchone("SELECT value FROM user_settings WHERE user_id=? AND key=?", (user_id, key))
        return str(row["value"]) if row else default

    async def set_setting(self, user_id: int, key: str, value: Any) -> None:
        await self.db.execute(
            "INSERT INTO user_settings(user_id,key,value) VALUES (?,?,?) ON CONFLICT(user_id,key) DO UPDATE SET value=excluded.value",
            (user_id, key, str(value)),
        )
