"""Typed Docker operations for chat: view, logs, start / stop / restart. Nothing else.

This replaces the old Dashboard's free-form Docker and `/ssh` features. There is no exec, no run, no rm, no prune, no
compose-down. Each action is one of three verbs on one validated container name, and:

  * viewing needs DOCKER_VIEW, logs LOGS_VIEW
  * start/stop/restart need DOCKER_CONTROL (admin); a *critical* container needs DOCKER_CONTROL_CRITICAL (super admin)
    and a second approver; an Operator may only *request* (DOCKER_REQUEST) and a CRITICAL_AUTHORIZE holder must approve
  * every action needs a confirmation bound to user + verb + container + the container's current identity, so a container
    that was recreated after the confirmation was shown voids it
  * the bot refuses to act on itself and on containers it is told are protected, and refuses while an update runs
  * the outcome is verified (running after start/restart, stopped after stop) and audited
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.core.exceptions import Busy, ConfirmationError, DockerError, NotFound, PermissionDenied, ValidationError
from app.core.permissions import Actor, Permission, Role, require
from app.core.redaction import safe_exc
from app.infrastructure.database.db import Database
from app.infrastructure.database.locks import LockManager
from app.infrastructure.docker import ContainerInfo, DockerClient, parse_ts
from app.infrastructure.docker.client import check_name
from app.services.audit_manager.service import AuditManager
from app.services.confirmation import ConfirmationService, plan_hash

ACTIONS = ("start", "stop", "restart")
UPDATE_LOCK = "update"


@dataclass(frozen=True)
class ActionPlan:
    name: str
    action: str
    critical: bool
    requires_second: bool
    plan_hash: str
    state: str | None
    image_ref: str
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class ActionResult:
    name: str
    action: str
    ok: bool
    detail: str
    operation_id: int


class DockerManager:
    def __init__(self, *, docker: DockerClient, db: Database, locks: LockManager, audit: AuditManager, confirmations: ConfirmationService,
                 is_critical: Callable[[ContainerInfo], bool] = lambda c: False, protected: frozenset[str] = frozenset(),
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 settle_timeout: float = 30.0, self_container_id: str | None = None) -> None:
        self.docker, self.db, self.locks, self.audit, self.confirmations = docker, db, locks, audit, confirmations
        self.is_critical, self.protected = is_critical, protected
        # Self-protection by identity, not only by name: in a container HOSTNAME is the short
        # container id, so renaming the container no longer makes the bot stoppable.
        host = (self_container_id or os.environ.get("HOSTNAME") or "").strip().lower()
        self.self_id_prefix = host if re.fullmatch(r"[0-9a-f]{12,64}", host) else None
        self.clock, self.sleep, self.settle_timeout = clock, sleep, settle_timeout

    # ------------------------------------------------------------------ read-only
    async def list(self, actor: Actor) -> list[ContainerInfo]:
        require(actor, Permission.DOCKER_VIEW)
        return sorted(await self.docker.containers(), key=lambda c: c.name)

    async def get(self, actor: Actor, name: str) -> ContainerInfo:
        require(actor, Permission.DOCKER_VIEW)
        c = await self.docker.get(name)
        if c is None:
            raise NotFound(f"container '{name}' not found")
        return c

    async def logs(self, actor: Actor, name: str, tail: int = 100) -> str:
        require(actor, Permission.LOGS_VIEW)
        return await self.docker.logs(name, tail)

    # ------------------------------------------------------------------ actions
    async def _plan(self, name: str, action: str) -> tuple[ActionPlan, ContainerInfo]:
        if action not in ACTIONS:
            raise ValidationError(f"action must be one of {ACTIONS}")
        check_name(name)                                   # validated here as well as in the client (defence in depth)
        c = await self.docker.get(name)
        if c is None:
            raise NotFound(f"container '{name}' not found")
        if (c.name in self.protected or c.id in self.protected
                or (self.self_id_prefix and c.id.lower().startswith(self.self_id_prefix))):
            raise ValidationError(f"'{c.name}' is protected: it cannot be controlled from the bot")
        critical = self.is_critical(c)
        warnings: list[str] = []
        if critical:
            warnings.append("Critical service: other services may depend on it.")
        if action == "stop" and c.labels.get("com.docker.compose.project"):
            warnings.append("It will stay stopped until someone starts it; a restart policy does not apply to a manual stop.")
        h = plan_hash({"n": c.name, "id": c.id, "img": c.image_id, "a": action, "state": c.state})
        return ActionPlan(c.name, action, critical, critical, h, c.state, c.image_ref, tuple(warnings)), c

    @staticmethod
    def _needed(plan: ActionPlan) -> Permission:
        return Permission.DOCKER_CONTROL_CRITICAL if plan.critical else Permission.DOCKER_CONTROL

    async def request(self, actor: Actor, name: str, action: str) -> tuple[ActionPlan, str]:
        """Build the plan and a confirmation. Operators get a token that needs a second approver (they may only request)."""
        plan, _ = await self._plan(name, action)
        if actor.role == Role.OPERATOR:
            require(actor, Permission.DOCKER_REQUEST)
            requires_second = True
        else:
            require(actor, self._needed(plan))
            requires_second = plan.requires_second
        token = await self.confirmations.create(actor, f"docker.{action}", plan.name, plan.plan_hash, requires_second=requires_second)
        return plan, token

    async def execute(self, actor: Actor, name: str, action: str, token: str) -> ActionResult:
        plan, _ = await self._plan(name, action)
        # Permission is re-checked against the actor's CURRENT role for every role. In
        # particular an admin demoted to operator after requesting cannot execute a token
        # that was issued without a second approver: operators may only execute tokens
        # that require (and received) second approval.
        conf = await self.confirmations.peek(token)
        if actor.role == Role.OPERATOR:
            require(actor, Permission.DOCKER_REQUEST)
            if conf is not None and not conf.requires_second:
                raise PermissionDenied(
                    "operators may only execute actions approved by a second approver; request it again as operator")
        else:
            require(actor, self._needed(plan))
        # Hold the SAME lock the update engine holds, for the whole action: mutual exclusion
        # is atomic in both directions (an update cannot start mid-action, and vice versa),
        # instead of a check-then-act is_locked race. The token is consumed only after the
        # lock is held, so a Busy refusal does not burn the confirmation.
        try:
            owner = await self.locks.acquire(UPDATE_LOCK, ttl=max(300.0, self.settle_timeout + 180.0))
        except Busy as e:
            raise Busy("an update is running; wait for it to finish before controlling containers") from e
        try:
            try:
                await self.confirmations.consume(token, actor, f"docker.{action}", plan.name, plan.plan_hash)
            except ConfirmationError as e:
                await self.audit.record(actor, f"docker.{action}", plan.name, result="denied", failure_reason=str(e))
                raise
            started = self.clock()
            op_id = await self.db.execute(
                "INSERT INTO operations(kind,target,status,requested_by,role,started_at,heartbeat_at,requested_state,previous_state) "
                "VALUES ('docker',?,'running',?,?,?,?,?,?)", (plan.name, actor.user_id, actor.role.value, started, started, action, plan.state or ""))
            ok, detail = False, ""
            try:
                await self.docker.container_action(plan.name, action)
                ok, detail = await self._settle(plan.name, action)
            except DockerError as e:
                detail = safe_exc(e)
            await self.db.execute("UPDATE operations SET status=?, finished_at=?, summary=? WHERE id=?",
                                  ("success" if ok else "failed", self.clock(), detail[:500], op_id))
            await self.audit.record(actor, f"docker.{action}", plan.name, previous=plan.state, requested=action, operation_id=op_id,
                                    result="ok" if ok else "failed", duration_ms=int((self.clock() - started) * 1000),
                                    failure_reason=None if ok else detail[:300], details={"critical": plan.critical})
            return ActionResult(plan.name, action, ok, detail, op_id)
        finally:
            await self.locks.release(UPDATE_LOCK, owner)

    async def _settle(self, name: str, action: str) -> tuple[bool, str]:
        want_running = action != "stop"
        deadline = self.clock() + self.settle_timeout
        last = "no state"
        while True:
            c = await self.docker.get(name)
            if c is None:
                return False, "the container disappeared"
            last = f"state={c.state}, health={c.health or 'n/a'}"
            if want_running:
                if c.running and not c.restarting and c.health in (None, "healthy") and (action == "start" or self.clock() - parse_ts(c.started_at) >= 0):
                    return True, f"running ({last})"
            elif not c.running:
                return True, f"stopped ({last})"
            if self.clock() >= deadline:
                return False, f"not in the expected state after {int(self.settle_timeout)}s ({last})"
            await self.sleep(2)


def summarize(c: ContainerInfo) -> dict[str, Any]:
    return {"name": c.name, "state": c.state, "health": c.health, "image": c.image_ref, "restarts": c.restart_count, "project": c.project}
