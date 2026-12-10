"""Confirmation tokens (ADR-5).

A confirmation is a database row, not a string the client can forge or replay:

* bound to the initiating user, the operation, the target and a hash of the *plan* that was shown;
* expires (default 120 s) and is single-use (consumed by one atomic UPDATE);
* invalidated if the plan changed between "show" and "confirm";
* can require a second approver (a different user holding CRITICAL_AUTHORIZE) for high-risk operations;
* is stored only as a SHA-256 hash, so a leaked database does not leak live confirmation tokens
  (tokens issued before this change simply stop working; they expire within the TTL anyway).
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.core.exceptions import ConfirmationError
from app.core.permissions import ROLE_PERMISSIONS, Actor, Permission, Role, require
from app.infrastructure.database.db import Database


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def plan_hash(plan: Any) -> str:
    """Stable hash of any JSON-serialisable plan."""
    blob = json.dumps(plan, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class Confirmation:
    token: str
    user_id: int
    operation: str
    target: str
    plan_hash: str
    params: dict[str, Any]
    expires_at: float
    requires_second: bool


class ConfirmationService:
    def __init__(self, db: Database, ttl_seconds: int = 120, clock: Callable[[], float] = time.time,
                 role_of: Callable[[int], Awaitable[Role | None]] | None = None) -> None:
        """`role_of` (optional, wired in bootstrap) re-checks at consume time that the second
        approver still holds CRITICAL_AUTHORIZE; without it only the approval-time check applies."""
        self.db = db
        self.ttl = ttl_seconds
        self.clock = clock
        self.role_of = role_of

    async def create(
        self,
        actor: Actor,
        operation: str,
        target: str,
        phash: str,
        *,
        params: dict[str, Any] | None = None,
        requires_second: bool = False,
        ttl: int | None = None,
    ) -> str:
        token = secrets.token_urlsafe(16)  # 128 bits; fits Telegram's 64-byte callback_data with a short prefix
        now = self.clock()
        await self.db.execute(
            "INSERT INTO confirmations(token,user_id,operation,target,plan_hash,params,created_at,expires_at,requires_second) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (_token_hash(token), actor.user_id, operation, target, phash, json.dumps(params or {}, default=str), now,
             now + (ttl or self.ttl), int(requires_second)),
        )
        return token

    async def approve(self, token: str, approver: Actor) -> None:
        """Second-approver step. The approver must differ from the initiator and hold CRITICAL_AUTHORIZE."""
        require(approver, Permission.CRITICAL_AUTHORIZE)

        def fn(c: sqlite3.Connection) -> None:
            row = c.execute("SELECT * FROM confirmations WHERE token=?", (_token_hash(token),)).fetchone()
            if not row or row["used_at"] is not None or row["expires_at"] <= self.clock():
                raise ConfirmationError("this confirmation is no longer valid")
            if not row["requires_second"]:
                raise ConfirmationError("this operation does not need a second approver")
            if row["user_id"] == approver.user_id:
                raise ConfirmationError("the second approval must come from a different user")
            if row["approved_at"] is not None:
                raise ConfirmationError("this operation was already approved by another super admin")
            changed = c.execute(
                "UPDATE confirmations SET approver_id=?, approved_at=? WHERE token=? AND approved_at IS NULL AND used_at IS NULL",
                (approver.user_id, self.clock(), _token_hash(token))).rowcount
            if changed != 1:
                raise ConfirmationError("this operation was already approved by another super admin")
        await self.db.tx(fn)

    async def consume(self, token: str, actor: Actor, operation: str, target: str, current_plan_hash: str) -> Confirmation:
        """Atomically validate and use the token. Raises ConfirmationError with a user-presentable reason."""
        if self.role_of is not None:
            pre = await self.db.fetchone("SELECT requires_second, approver_id FROM confirmations WHERE token=?",
                                         (_token_hash(token),))
            if pre and pre["requires_second"] and pre["approver_id"] is not None:
                role = await self.role_of(int(pre["approver_id"]))
                if role is None or Permission.CRITICAL_AUTHORIZE not in ROLE_PERMISSIONS[role]:
                    raise ConfirmationError("the second approver no longer holds critical.authorize; start again")

        def fn(c: sqlite3.Connection) -> Confirmation:
            row = c.execute("SELECT * FROM confirmations WHERE token=?", (_token_hash(token),)).fetchone()
            now = self.clock()
            if not row:
                raise ConfirmationError("unknown confirmation")
            if row["used_at"] is not None:
                raise ConfirmationError("this confirmation was already used")
            if row["expires_at"] <= now:
                raise ConfirmationError("this confirmation expired; start the operation again")
            if row["user_id"] != actor.user_id:
                raise ConfirmationError("this confirmation belongs to another user")
            if row["operation"] != operation or row["target"] != target:
                raise ConfirmationError("this confirmation is for a different operation")
            if row["plan_hash"] != current_plan_hash:
                c.execute("UPDATE confirmations SET used_at=?, used_note='plan_changed' WHERE token=? AND used_at IS NULL",
                          (now, _token_hash(token)))
                raise ConfirmationError("the plan changed after you were shown it; review it again")
            if row["requires_second"] and row["approved_at"] is None:
                raise ConfirmationError("a second approver has not approved this operation yet")
            changed = c.execute(
                "UPDATE confirmations SET used_at=?, used_note='consumed' WHERE token=? AND used_at IS NULL AND expires_at>?",
                (now, _token_hash(token), now),
            ).rowcount
            if changed != 1:  # lost a race with another tap
                raise ConfirmationError("this confirmation was already used")
            return Confirmation(
                token=token, user_id=row["user_id"], operation=row["operation"], target=row["target"],
                plan_hash=row["plan_hash"], params=json.loads(row["params"]), expires_at=row["expires_at"],
                requires_second=bool(row["requires_second"]),
            )
        # tx() rolls back on exception; the 'plan_changed' invalidation must persist, so commit it separately
        try:
            return await self.db.tx(fn)
        except ConfirmationError as e:
            if "plan changed" in str(e):
                await self.db.execute(
                    "UPDATE confirmations SET used_at=?, used_note='plan_changed' WHERE token=? AND used_at IS NULL",
                    (self.clock(), _token_hash(token)),
                )
            raise

    async def peek(self, token: str) -> Confirmation | None:
        """Read a confirmation without using it (the bot needs to know which operation a button belongs to). Grants nothing:
        execution still goes through `consume` with the full binding checks."""
        row = await self.db.fetchone("SELECT * FROM confirmations WHERE token=?", (_token_hash(token),))
        if not row:
            return None
        return Confirmation(token=token, user_id=row["user_id"], operation=row["operation"], target=row["target"], plan_hash=row["plan_hash"],
                            params=json.loads(row["params"]), expires_at=row["expires_at"], requires_second=bool(row["requires_second"]))

    async def cancel(self, token: str, actor: Actor) -> bool:
        """Requester cancels their own confirmation. Returns True if it was still live."""
        n = await self.db.execute_rowcount(
            "UPDATE confirmations SET used_at=?, used_note='cancelled' WHERE token=? AND user_id=? AND used_at IS NULL",
            (self.clock(), _token_hash(token), actor.user_id),
        )
        return n == 1

    async def reject(self, token: str, approver: Actor) -> bool:
        """Second approver declines: the confirmation dies immediately (instead of lingering to
        TTL while the requester waits). Approver must hold CRITICAL_AUTHORIZE and not be the requester."""
        require(approver, Permission.CRITICAL_AUTHORIZE)
        n = await self.db.execute_rowcount(
            "UPDATE confirmations SET used_at=?, used_note='rejected' "
            "WHERE token=? AND user_id != ? AND requires_second=1 AND used_at IS NULL AND expires_at > ?",
            (self.clock(), _token_hash(token), approver.user_id, self.clock()),
        )
        return n == 1

    async def purge_expired(self, older_than_seconds: float = 3600) -> int:
        return await self.db.execute_rowcount("DELETE FROM confirmations WHERE expires_at < ?", (self.clock() - older_than_seconds,))
