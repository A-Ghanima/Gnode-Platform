"""Telegram handlers. Thin by design: parse the callback, call a service, render the result.

Rules kept here:
- no handler decides authorization; services call `require()` (the few service-less actions call it explicitly)
- state-changing actions go through a confirmation token bound to the user (docker, updates,
  backup run, user approve/role/block/unblock); critical ones need a second approver who sees the plan
- a callback query is answered exactly once (Telegram rejects a second answer); errors after
  the answer are delivered as a message edit/send, never as a second callback answer
- malformed/stale callback data gets the localized "expired" alert, never an internal error
- no shell, no free-text commands that reach Docker or the OS
- unexpected errors give the user a reference id and log the details (redacted)
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, ErrorEvent, InlineKeyboardMarkup, Message

from app.bot import ui
from app.bot.context import Services
from app.bot.i18n import tr
from app.core.exceptions import (
    Busy,
    ConfirmationError,
    DockerUnavailable,
    NotFound,
    PermissionDenied,
    ValidationError,
)
from app.core.permissions import Actor, Permission, Role, require
from app.core.redaction import ev, redact, safe_exc
from app.infrastructure.docker.client import ContainerInfo
from app.services.confirmation import Confirmation, plan_hash
from app.services.update_manager.engine import ALL_TARGET, OP_ALL, OP_EXECUTE

log = logging.getLogger("bot")
_REG: list[tuple[str, tuple[Any, ...], Callable[..., Awaitable[Any]]]] = []

# Callback queries already answered are marked on the object itself (Telegram allows
# exactly one answer per query; callback ids are not globally unique across restarts).
# Approval messages sent per token, so sibling buttons can be disabled after approve/reject.
_APPROVAL_MSGS: OrderedDict[str, list[tuple[int, int]]] = OrderedDict()
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_HASH_RE = re.compile(r"^[0-9a-f]{10}$")
_UNIT_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_VK_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def _registrar(kind: str) -> Callable[..., Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]]:
    def with_filters(*filters: Any) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
        def wrap(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
            _REG.append((kind, filters, fn))
            return fn
        return wrap
    return with_filters


on_message, on_callback, on_errors = _registrar("message"), _registrar("callback_query"), _registrar("errors")


def build_router() -> Router:
    """A fresh Router per Dispatcher (aiogram routers can be attached only once, which matters for tests)."""
    r = Router(name="gnode")
    for kind, filters, fn in _REG:
        getattr(r, kind).register(fn, *filters)
    return r


AUDIT_PAGE = 10
SAFE_ERRORS = (PermissionDenied, Busy, ConfirmationError, ValidationError, NotFound)   # messages are written for users
OP_BACKUP_RUN = "backup.run"
OP_USER = "user.change"


# ---------------------------------------------------------------------------------------------------- helpers
async def answer_cq(cq: CallbackQuery, text: str | None = None, *, alert: bool = False) -> None:
    """Answer a callback query at most once; later calls are no-ops (errors go via message)."""
    if getattr(cq, "_gnode_answered", False):
        return
    object.__setattr__(cq, "_gnode_answered", True)
    with contextlib.suppress(TelegramAPIError):
        await cq.answer((text or "")[:190] or None, show_alert=alert)


async def bad(cq: CallbackQuery, lang: str) -> None:
    await answer_cq(cq, tr(lang, "expired"), alert=True)


def _int(value: str, lo: int = 0, hi: int = 10**12) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if lo <= n <= hi else None


class Editor:
    """Edits one message with progress lines, at most once per `interval` seconds."""

    def __init__(self, message: Message | None, lang: str, title: str, interval: float = 2.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.message, self.title, self.interval, self.clock = message, title, interval, clock
        self.lines: list[str] = []
        self._last = -1e9
        self._dirty = False

    async def __call__(self, line: str) -> None:
        self.lines.append(line)
        self._dirty = True
        now = self.clock()
        if now - self._last < self.interval:
            return
        self._last = now
        await self._render()

    async def flush(self) -> None:
        """Render any lines held back by the rate limit (final progress must not be lost)."""
        if self._dirty:
            self._last = self.clock()
            await self._render()

    async def _render(self) -> None:
        self._dirty = False
        if self.message is None:
            return
        body = "\n".join(ui.esc(x) for x in self.lines[-12:])
        text = ui.clip(f"<b>{ui.esc(self.title)}</b>\n<pre>{body}</pre>")
        with contextlib.suppress(TelegramAPIError):
            await self.message.edit_text(text)


async def show(event: CallbackQuery | Message, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Render ``text``; for callbacks edit in place, fall back to a new message, answer once."""
    text = ui.clip(text)
    if isinstance(event, Message):
        await event.answer(text, reply_markup=markup)
        return
    msg = event.message
    try:
        if isinstance(msg, Message):
            try:
                await msg.edit_text(text, reply_markup=markup)
            except TelegramBadRequest as e:
                if "not modified" not in str(e):
                    raise
        elif msg is not None and getattr(msg, "chat", None) is not None and event.bot is not None:
            await event.bot.send_message(msg.chat.id, text, reply_markup=markup)   # inaccessible/old message
        else:
            await answer_cq(event, re.sub(r"<[^>]+>", "", text)[:190], alert=True)
            return
    except TelegramAPIError:
        # Edit failed (message too old/deleted/...): deliver as a fresh message instead of a dead button.
        if isinstance(msg, Message):
            await msg.answer(text, reply_markup=markup)
        elif msg is not None and getattr(msg, "chat", None) is not None and event.bot is not None:
            await event.bot.send_message(msg.chat.id, text, reply_markup=markup)
        else:
            raise
    await answer_cq(event)


async def container_by_hash(svc: Services, actor: Actor, h: str) -> ContainerInfo:
    for c in await svc.docker.list(actor):
        if ui.chash(c.name) == h:
            return c
    raise NotFound("container not found")


async def approvers(svc: Services, requester: int) -> list[int]:
    rows = await svc.db.fetchall(
        "SELECT telegram_id FROM users WHERE status='active' AND role=? AND telegram_id<>? ORDER BY telegram_id",
        (Role.SUPER_ADMIN.value, requester))
    return [int(r["telegram_id"]) for r in rows]


def _expiry_seconds(conf: Confirmation | None, svc: Services) -> int:
    if conf is not None:
        return max(0, int(conf.expires_at - time.time()))
    return int(svc.settings.confirmation_ttl_seconds)


async def ask_approvers(bot: Bot, svc: Services, actor: Actor, token: str, op: str, target: str,
                        summary: str = "", conf: Confirmation | None = None) -> int:
    """Ask every other super admin, with the plan summary and expiry. Returns how many were reached."""
    sent = 0
    seconds = _expiry_seconds(conf, svc)
    for uid in await approvers(svc, actor.user_id):
        lang = await svc.users.language_of(uid, svc.settings.language)
        text = ui.clip(tr(lang, "approval_request_plan", who=actor.label(), op=op, target=target,
                          summary=summary or target, seconds=seconds))
        # tr() output contains dynamic values: escape the whole thing (catalog has no markup).
        text = ui.esc(text)
        try:
            msg = await bot.send_message(uid, text, reply_markup=ui.approve_keyboard(lang, token))
            sent += 1
            _APPROVAL_MSGS.setdefault(token, []).append((uid, msg.message_id))
            while len(_APPROVAL_MSGS) > 200:
                _APPROVAL_MSGS.popitem(last=False)
        except TelegramAPIError as e:
            ev(log, "approval.notify_failed", logging.WARNING, approver=uid, error=safe_exc(e))
    return sent


async def _disable_siblings(bot: Bot, token: str) -> None:
    for chat_id, message_id in _APPROVAL_MSGS.pop(token, []):
        with contextlib.suppress(TelegramAPIError):
            await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)


async def _second_note(bot: Bot, svc: Services, actor: Actor, lang: str, token: str, op: str,
                       target: str, summary: str, conf: Confirmation | None) -> str:
    sent = await ask_approvers(bot, svc, actor, token, op, target, summary, conf)
    if sent == 0:
        return ui.esc(tr(lang, "no_approver"))
    return ui.esc(tr(lang, "needs_second")) + "\n" + ui.esc(
        tr(lang, "expires_in", seconds=_expiry_seconds(conf, svc)))


# ---------------------------------------------------------------------------------------------------- commands
@on_message(Command("start", "menu"))
async def cmd_start(message: Message, actor: Actor, lang: str) -> None:
    text, markup = ui.main_menu(lang, actor)
    await message.answer(text, reply_markup=markup)


@on_message(Command("help"))
async def cmd_help(message: Message, lang: str) -> None:
    text, markup = ui.help_view(lang)
    await message.answer(text, reply_markup=markup)


@on_message(F.text)
async def any_text(message: Message, actor: Actor, lang: str, svc: Services, bot: Bot) -> None:
    if (message.text or "").strip().lower() in ("cls", "clear", "/cls", "/clear"):
        await _clear_chat(bot, message.chat.id, message.message_id)
        try:
            text, markup = await _status(svc, actor, lang)
        except PermissionDenied:
            text, markup = ui.main_menu(lang, actor)
        await message.answer(text, reply_markup=markup)
        return
    text, markup = ui.main_menu(lang, actor)
    await message.answer(text, reply_markup=markup)


async def _clear_chat(bot: Bot, chat_id: int, last_id: int, span: int = 1000) -> int:
    deleted = 0
    ids = list(range(last_id, max(0, last_id - span), -1))
    for i in range(0, len(ids), 100):
        batch = ids[i:i + 100]
        try:
            await bot.delete_messages(chat_id, batch)
            deleted += len(batch)
        except TelegramAPIError:
            for mid in batch:
                with contextlib.suppress(TelegramAPIError):
                    await bot.delete_message(chat_id, mid)
                    deleted += 1
    return deleted


@on_message()
async def any_other_message(message: Message, actor: Actor, lang: str) -> None:
    """Non-text messages (photo/sticker/voice/...) also just show the menu, never silence."""
    text, markup = ui.main_menu(lang, actor)
    await message.answer(text, reply_markup=markup)


# ---------------------------------------------------------------------------------------------------- menus
@on_callback(F.data.startswith("m:"))
async def on_menu(cq: CallbackQuery, actor: Actor, lang: str, svc: Services) -> None:
    parts = (cq.data or "").split(":")
    where = parts[1] if len(parts) > 1 else ""
    page = _int(parts[2], 0, 10000) if len(parts) > 2 else 0
    if page is None or len(parts) > 3:
        await bad(cq, lang)
        return
    if where == "home":
        text, markup = ui.main_menu(lang, actor)
    elif where == "help":
        text, markup = ui.help_view(lang)
    elif where == "status":
        text, markup = await _status(svc, actor, lang)
    elif where == "docker":
        text, markup = ui.docker_list_view(lang, await svc.docker.list(actor), page)
    elif where == "backup":
        require(actor, Permission.BACKUP_VIEW)
        text, markup = ui.backup_view(lang, await svc.backups.status_summary(), actor)
    elif where == "update":
        text, markup = await _updates(svc, actor, lang, page)
    elif where == "audit":
        text, markup = await _audit(svc, actor, lang, None)
    elif where == "users":
        require(actor, Permission.USER_VIEW)
        rows = [dict(r) for r in await svc.users.list_users(actor)]
        text, markup = ui.users_view(lang, rows, actor, page)
    elif where == "settings":
        require(actor, Permission.SETTINGS_VIEW)
        text, markup = ui.settings_view(lang, await svc.users.get_setting(actor.user_id, "notify", "on") != "off")
    else:
        await bad(cq, lang)
        return
    await show(cq, text, markup)


async def _status(svc: Services, actor: Actor, lang: str) -> tuple[str, InlineKeyboardMarkup]:
    require(actor, Permission.STATUS_VIEW)
    snap = await svc.monitor.snapshot()
    docker_down = False
    try:
        ctrs = await svc.docker.list(actor)
    except DockerUnavailable:
        ctrs, docker_down = [], True
    running = sum(1 for c in ctrs if c.running)
    unhealthy = sum(1 for c in ctrs if c.health == "unhealthy" or c.restarting)
    summary = await svc.backups.status_summary()
    now = time.time()
    ok = sum(1 for s in summary if s["last_at"] and s["verify"] == "ok" and now - s["last_at"] < 36 * 3600)
    n = len(svc.checker.candidates()) if svc.checker and svc.settings.updates_enabled else None
    return ui.status_view(lang, snap, running, len(ctrs), unhealthy, ok, len(summary), n, docker_down=docker_down)


async def _updates(svc: Services, actor: Actor, lang: str, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    require(actor, Permission.UPDATE_VIEW)
    views = svc.checker.unit_views() if svc.checker else []
    return ui.update_list_view(lang, views, actor, svc.settings.updates_enabled and svc.updates is not None,
                               svc.settings.dry_run, page)


async def _audit(svc: Services, actor: Actor, lang: str, before_id: int | None) -> tuple[str, InlineKeyboardMarkup]:
    require(actor, Permission.AUDIT_VIEW)
    if before_id is None:
        rows = await svc.db.fetchall(
            "SELECT id,ts AS created_at,event_type,target,result,user_id FROM audit_events ORDER BY id DESC LIMIT ?",
            (AUDIT_PAGE + 1,))
    else:
        rows = await svc.db.fetchall(
            "SELECT id,ts AS created_at,event_type,target,result,user_id FROM audit_events WHERE id<? "
            "ORDER BY id DESC LIMIT ?", (before_id, AUDIT_PAGE + 1))
    has_next = len(rows) > AUDIT_PAGE
    page_rows = [dict(r) for r in rows[:AUDIT_PAGE]]
    cursor = int(page_rows[-1]["id"]) if has_next and page_rows else None
    return ui.audit_view(lang, page_rows, has_next=has_next, next_cursor=cursor, is_first=before_id is None)


@on_callback(F.data.startswith("a:"))
async def on_audit(cq: CallbackQuery, actor: Actor, lang: str, svc: Services) -> None:
    parts = (cq.data or "").split(":")
    if parts == ["a", "f"]:
        text, markup = await _audit(svc, actor, lang, None)
    elif len(parts) == 3 and parts[1] == "c" and (cursor := _int(parts[2], 1)) is not None:
        text, markup = await _audit(svc, actor, lang, cursor)
    else:
        await bad(cq, lang)
        return
    await show(cq, text, markup)


# ---------------------------------------------------------------------------------------------------- docker
@on_callback(F.data.startswith("d:"))
async def on_docker(cq: CallbackQuery, actor: Actor, lang: str, svc: Services, bot: Bot) -> None:
    parts = (cq.data or "").split(":")
    kind = parts[1] if len(parts) > 1 else ""
    if kind in ("i", "l") and len(parts) == 3 and _HASH_RE.match(parts[2]):
        c = await container_by_hash(svc, actor, parts[2])
        if kind == "i":
            text, markup = ui.docker_info_view(lang, c, actor)
        else:
            logs = await svc.docker.logs(actor, c.name, tail=80)
            text, markup = ui.logs_view(lang, c.name, logs)
        await show(cq, text, markup)
    elif kind == "a" and len(parts) == 4 and parts[2] in ("start", "stop", "restart") and _HASH_RE.match(parts[3]):
        action, h = parts[2], parts[3]
        c = await container_by_hash(svc, actor, h)
        plan, token = await svc.docker.request(actor, c.name, action)
        conf = await svc.confirmations.peek(token)
        lines = [f"<b>{ui.esc(tr(lang, 'plan_action', action=action, name=plan.name))}</b>",
                 f"{ui.esc(plan.image_ref)} ({ui.esc(plan.state or '?')})"]
        lines += [f"⚠ {ui.esc(w)}" for w in plan.warnings]
        if plan.critical:
            lines.append(ui.esc(tr(lang, "critical_note")))
        lines.append(ui.esc(tr(lang, "expires_in", seconds=_expiry_seconds(conf, svc))))
        if conf and conf.requires_second:
            summary = f"{action} {plan.name}\n{plan.image_ref} ({plan.state or '?'})"
            lines.append(await _second_note(bot, svc, actor, lang, token, f"docker.{action}", plan.name, summary, conf))
        await show(cq, "\n".join(lines), ui.confirm_keyboard(lang, token))
    else:
        await bad(cq, lang)


# ---------------------------------------------------------------------------------------------------- confirmations
@on_callback(F.data.startswith("ok:"))
async def on_confirm(cq: CallbackQuery, actor: Actor, lang: str, svc: Services, bot: Bot) -> None:
    token = (cq.data or "")[3:]
    if not _TOKEN_RE.match(token):
        await bad(cq, lang)
        return
    conf = await svc.confirmations.peek(token)
    if conf is None:
        await answer_cq(cq, tr(lang, "expired"), alert=True)
        return
    if conf.user_id != actor.user_id:
        await answer_cq(cq, tr(lang, "denied"), alert=True)
        return
    msg = cq.message if isinstance(cq.message, Message) else None
    await _dispatch(cq, actor, lang, svc, bot, conf, msg)


async def _dispatch(cq: CallbackQuery, actor: Actor, lang: str, svc: Services, bot: Bot,
                    conf: Confirmation, msg: Message | None) -> None:
    op = conf.operation
    if op.startswith("docker."):
        action = op.split(".", 1)[1]
        res = await svc.docker.execute(actor, conf.target, action, conf.token)
        key = "action_ok" if res.ok else "action_failed"
        await show(cq, ui.esc(tr(lang, key, op=action, target=res.name, detail=res.detail)),
                   ui.kb([ui.back(lang, "docker")]))
    elif op == OP_EXECUTE and svc.updates is not None:
        editor = Editor(msg, lang, tr(lang, "update_title"))
        try:
            res_u = await svc.updates.execute(actor, conf.target, conf.token, progress=editor)
        finally:
            await editor.flush()
        text = f"<b>{ui.esc(res_u.name)}: {ui.esc(res_u.status)}</b>\n{ui.esc(res_u.summary)}"
        if res_u.recovery:
            text += f"\n<pre>{ui.esc(res_u.recovery)}</pre>"
        await show(cq, text, ui.kb([ui.back(lang, "update")]))
    elif op == OP_ALL and conf.target == ALL_TARGET and svc.updates is not None:
        editor = Editor(msg, lang, tr(lang, "update_title"))
        try:
            results = await svc.updates.update_all(actor, conf.token, progress=editor)
        finally:
            await editor.flush()
        text = "\n".join(f"{ui.esc(r.name)}: <b>{ui.esc(r.status)}</b> {ui.esc(r.summary)}"
                         for r in results) or ui.esc(tr(lang, "no_updates"))
        await show(cq, text, ui.kb([ui.back(lang, "update")]))
    elif op == OP_BACKUP_RUN:
        await _run_backup(cq, actor, lang, svc, conf, msg)
    elif op == OP_USER:
        await _run_user_change(cq, actor, lang, svc, bot, conf)
    else:
        await bad(cq, lang)


async def _run_backup(cq: CallbackQuery, actor: Actor, lang: str, svc: Services,
                      conf: Confirmation, msg: Message | None) -> None:
    require(actor, Permission.BACKUP_RUN)
    targets = [str(t) for t in conf.params.get("targets", [])]
    current = [str(s["target"]) for s in await svc.backups.status_summary()]
    if targets != current:
        raise ConfirmationError(tr(lang, "expired"))
    await svc.confirmations.consume(conf.token, actor, OP_BACKUP_RUN, conf.target, plan_hash(conf.params))
    await answer_cq(cq)                       # long operation: stop the spinner, errors go via message
    editor = Editor(msg, lang, tr(lang, "backup_title"))
    await editor(tr(lang, "backup_started"))
    await editor.flush()
    kwargs: dict[str, Any] = {}
    if "progress" in inspect.signature(svc.backups.run).parameters:
        kwargs["progress"] = editor
    try:
        res = await svc.backups.run(actor, **kwargs)
    finally:
        await editor.flush()
    done = sum(1 for r in res.results if r.status == "success")
    failed = sum(1 for r in res.results if r.status == "failed")
    lines = [ui.esc(tr(lang, "backup_result", status=res.status, done=done, failed=failed))]
    lines += [f"• <code>{ui.esc(r.target_id)}</code> {ui.esc(r.status)} {ui.esc(redact(r.error or '')[:120])}"
              for r in res.results]
    await show(cq, "\n".join(lines), ui.kb([ui.back(lang, "backup")]))


async def _run_user_change(cq: CallbackQuery, actor: Actor, lang: str, svc: Services, bot: Bot,
                           conf: Confirmation) -> None:
    require(actor, Permission.USER_MANAGE)
    p = conf.params
    uid = _int(str(p.get("uid", "")), 1)
    action = str(p.get("action", ""))
    if uid is None or action not in ("approve", "role", "block", "unblock"):
        await bad(cq, lang)
        return
    row = await svc.users.get(uid)
    if row is None:
        raise NotFound("user not found")
    # Stale-button guard: the state shown when the plan was made must still hold.
    if str(row["status"]) != str(p.get("from_status")) or str(row["role"]) != str(p.get("from_role")):
        await show(cq, ui.esc(tr(lang, "stale_state")),
                   ui.user_detail_view(lang, dict(row), actor)[1])
        return
    if action == "approve" and row["status"] != "pending":
        await show(cq, ui.esc(tr(lang, "stale_state")), ui.user_detail_view(lang, dict(row), actor)[1])
        return
    if action == "unblock" and row["status"] != "blocked":
        await show(cq, ui.esc(tr(lang, "stale_state")), ui.user_detail_view(lang, dict(row), actor)[1])
        return
    if action == "block" and row["status"] == "blocked":
        await show(cq, ui.esc(tr(lang, "stale_state")), ui.user_detail_view(lang, dict(row), actor)[1])
        return
    await svc.confirmations.consume(conf.token, actor, OP_USER, conf.target, plan_hash(conf.params))
    if action == "approve":
        await svc.users.approve(actor, uid)
    elif action == "role":
        await svc.users.set_role(actor, uid, Role(str(p["role"])))
    elif action == "block":
        await svc.users.block(actor, uid)
    else:
        await svc.users.unblock(actor, uid)
    row = await svc.users.get(uid)
    if row is None:
        raise NotFound("user not found")
    ulang = await svc.users.language_of(uid, svc.settings.language)
    with contextlib.suppress(TelegramAPIError):
        await bot.send_message(uid, ui.esc(tr(ulang, "user_changed_notify",
                                              role=row["role"], status=row["status"])))
    text, markup = ui.user_detail_view(lang, dict(row), actor)
    await show(cq, ui.esc(tr(lang, "user_done")) + "\n" + text, markup)


@on_callback(F.data.startswith("no:"))
async def on_cancel(cq: CallbackQuery, actor: Actor, lang: str, svc: Services, bot: Bot) -> None:
    token = (cq.data or "")[3:]
    if not _TOKEN_RE.match(token):
        await bad(cq, lang)
        return
    conf = await svc.confirmations.peek(token)
    if conf is not None and conf.user_id != actor.user_id and conf.requires_second:
        await _reject(cq, actor, lang, svc, bot, conf)      # old approver Cancel buttons reject for real
        return
    await svc.confirmations.cancel(token, actor)
    await _disable_siblings(bot, token)
    text, markup = ui.main_menu(lang, actor)
    await show(cq, text, markup)


@on_callback(F.data.startswith("rj:"))
async def on_reject(cq: CallbackQuery, actor: Actor, lang: str, svc: Services, bot: Bot) -> None:
    token = (cq.data or "")[3:]
    if not _TOKEN_RE.match(token):
        await bad(cq, lang)
        return
    conf = await svc.confirmations.peek(token)
    if conf is None:
        await answer_cq(cq, tr(lang, "expired"), alert=True)
        return
    await _reject(cq, actor, lang, svc, bot, conf)


async def _reject(cq: CallbackQuery, actor: Actor, lang: str, svc: Services, bot: Bot,
                  conf: Confirmation) -> None:
    require(actor, Permission.CRITICAL_AUTHORIZE)
    if conf.user_id == actor.user_id:
        await answer_cq(cq, tr(lang, "denied"), alert=True)
        return
    reject = getattr(svc.confirmations, "reject", None)
    if callable(reject):
        await reject(conf.token, actor)
    else:
        # ConfirmationService.cancel() only cancels for the requester; the approver is
        # authorized above, so cancel on the requester's behalf and audit it.
        await svc.confirmations.cancel(conf.token, Actor(conf.user_id, Role.SUPER_ADMIN))
    await svc.audit.record(actor, "confirmation.reject", conf.target, requested=conf.operation, result="ok")
    await _disable_siblings(bot, conf.token)
    await show(cq, ui.esc(tr(lang, "rejected_ok")), None)
    rlang = await svc.users.language_of(conf.user_id, svc.settings.language)
    with contextlib.suppress(TelegramAPIError):
        await bot.send_message(conf.user_id, ui.esc(tr(rlang, "rejected_notify", target=conf.target)))


@on_callback(F.data.startswith("ap:"))
async def on_approve(cq: CallbackQuery, actor: Actor, lang: str, svc: Services, bot: Bot) -> None:
    token = (cq.data or "")[3:]
    if not _TOKEN_RE.match(token):
        await bad(cq, lang)
        return
    conf = await svc.confirmations.peek(token)
    if conf is None:
        await answer_cq(cq, tr(lang, "expired"), alert=True)
        return
    await svc.confirmations.approve(token, actor)          # enforces CRITICAL_AUTHORIZE and requester != approver
    await svc.audit.record(actor, "confirmation.approve", conf.target, requested=conf.operation, result="ok")
    await _disable_siblings(bot, token)
    await show(cq, ui.esc(tr(lang, "approved_ok")), None)
    rlang = await svc.users.language_of(conf.user_id, svc.settings.language)
    note = ui.esc(tr(rlang, "approved_notify", target=conf.target)) + "\n" + ui.esc(
        tr(rlang, "expires_in", seconds=_expiry_seconds(conf, svc)))
    with contextlib.suppress(TelegramAPIError):
        await bot.send_message(conf.user_id, note, reply_markup=ui.confirm_keyboard(rlang, token))


# ---------------------------------------------------------------------------------------------------- backups
@on_callback(F.data.startswith("b:"))
async def on_backup(cq: CallbackQuery, actor: Actor, lang: str, svc: Services) -> None:
    parts = (cq.data or "").split(":")
    kind = parts[1] if len(parts) > 1 else ""
    back_kb = ui.kb([ui.back(lang, "backup")])
    if kind == "run" and len(parts) == 2:
        require(actor, Permission.BACKUP_RUN)
        targets = [str(s["target"]) for s in await svc.backups.status_summary()]
        params: dict[str, Any] = {"targets": targets}
        token = await svc.confirmations.create(actor, OP_BACKUP_RUN, "all", plan_hash(params), params=params)
        conf = await svc.confirmations.peek(token)
        text = ui.esc(tr(lang, "confirm_backup", targets=", ".join(targets) or "-")) + "\n" + ui.esc(
            tr(lang, "expires_in", seconds=_expiry_seconds(conf, svc)))
        await show(cq, text, ui.confirm_keyboard(lang, token))
    elif kind == "ver" and len(parts) == 2:
        out = await svc.backups.verify_latest(actor)
        lines = [ui.esc(tr(lang, "verify_result", target=t,
                           state=("ok" if ok else tr(lang, "verify_failed", detail=redact(str(d))[:180]))))
                 for t, (ok, d) in out.items()]
        await show(cq, "\n".join(lines) or ui.esc(tr(lang, "backup_none")), back_kb)
    elif kind == "jobs" and len(parts) == 2:
        require(actor, Permission.BACKUP_VIEW)
        jobs = await svc.backups.list_jobs(limit=8)
        arts = await svc.backups.list_artifacts(limit=6)
        lines = [f"<b>{ui.esc(tr(lang, 'btn_backup_jobs'))}</b>"]
        for j in jobs:
            lines.append(f"#{j['id']} {ui.esc(j['kind'])}/{ui.esc(j['trigger'])} {ui.esc(j['status'])} "
                         f"{ui.esc(ui.fmt_age(j['started_at'], lang=lang))}")
        rows: list[list[Any]] = []
        if actor.has(Permission.BACKUP_RESTORE_PLAN):
            rows += [[ui.button(f"{a['target_id']} #{a['id']}"[:40], "b", "rp", a["id"])] for a in arts]
        rows.append(ui.back(lang, "backup"))
        await show(cq, "\n".join(lines), ui.kb(rows))
    elif kind == "ret" and len(parts) == 2:
        planned = await svc.backups.apply_retention(actor, dry_run=True)
        n = sum(1 for d in planned if isinstance(d, dict) and d.get("action") == "delete")
        await show(cq, ui.esc(tr(lang, "retention_preview", n=n)), back_kb)
    elif kind == "rp" and len(parts) == 3 and (aid := _int(parts[2], 1)) is not None:
        plan = await svc.backups.restore_plan(actor, aid)
        lines = [f"<b>{ui.esc(tr(lang, 'restore_plan'))}</b> #{plan.artifact_id} {ui.esc(plan.target_id)}",
                 ("✅ " if plan.integrity_ok else "❌ ") + ui.esc(plan.integrity_detail)]
        lines += [f"{i}. {ui.esc(s)}" for i, s in enumerate(plan.steps, 1)]
        lines += [f"⚠ {ui.esc(w)}" for w in plan.warnings]
        await show(cq, "\n".join(lines), back_kb)
    else:
        await bad(cq, lang)


# ---------------------------------------------------------------------------------------------------- updates
@on_callback(F.data.startswith("u:"))
async def on_update(cq: CallbackQuery, actor: Actor, lang: str, svc: Services, bot: Bot) -> None:
    parts = (cq.data or "").split(":")
    kind = parts[1] if len(parts) > 1 else ""
    if svc.updates is None or svc.checker is None or not svc.settings.updates_enabled:
        await show(cq, ui.esc(tr(lang, "updates_disabled")), ui.kb([ui.back(lang)]))
        return
    if kind == "s" and len(parts) == 2:
        require(actor, Permission.UPDATE_CHECK)
        res = await svc.checker.scan(trigger="manual")
        await svc.audit.record(actor, "update.scan", "all", result="ok")
        text, markup = await _updates(svc, actor, lang)
        await show(cq, ui.esc(tr(lang, "scan_done", count=res.get("count", 0), updates=res.get("updates", 0),
                                 errors=res.get("errors", 0))) + "\n\n" + text, markup)
    elif kind == "i" and len(parts) == 3 and _UNIT_RE.match(parts[2]):
        plan = await svc.updates.plan(actor, parts[2])
        unit = svc.checker.unit(parts[2])
        vk = unit.vk if unit else ""
        await show(cq, ui.plan_text(lang, plan), ui.unit_keyboard(lang, parts[2], actor, plan.ok, vk))
    elif kind == "r" and len(parts) == 3 and _UNIT_RE.match(parts[2]):
        plan, token = await svc.updates.request(actor, parts[2])
        text = ui.plan_text(lang, plan)
        if token is None:
            await show(cq, text, ui.kb([ui.back(lang, "update")]))
            return
        conf = await svc.confirmations.peek(token)
        text += "\n" + ui.esc(tr(lang, "expires_in", seconds=_expiry_seconds(conf, svc)))
        if plan.critical:
            summary = "\n".join(f"{m.item.name}: {m.cur or '?'} -> {m.target or '?'} ({m.mode})"
                                for m in plan.members) or plan.name
            text += "\n" + await _second_note(bot, svc, actor, lang, token, OP_EXECUTE, plan.name, summary, conf)
        await show(cq, text, ui.confirm_keyboard(lang, token))
    elif kind == "x" and len(parts) == 4 and _UNIT_RE.match(parts[2]) and _VK_RE.match(parts[3]):
        require(actor, Permission.UPDATE_CHECK)
        unit = svc.checker.unit(parts[2])
        if unit is None:
            raise NotFound("unknown update unit")
        if unit.vk != parts[3]:
            text, markup = await _updates(svc, actor, lang)
            await show(cq, ui.esc(tr(lang, "dismiss_stale")) + "\n\n" + text, markup)
            return
        await svc.checker.dismiss(unit.id, parts[3], actor.user_id)
        await svc.audit.record(actor, "update.dismiss", unit.id, result="ok")
        text, markup = await _updates(svc, actor, lang)
        await show(cq, text, markup)
    elif kind == "A" and len(parts) == 2:
        plans, skipped, token = await svc.updates.request_all(actor)
        lines = [f"<b>{ui.esc(tr(lang, 'btn_update_all'))}</b>", ui.mode_line(lang, svc.settings.dry_run)]
        for p in plans:
            lines.append(("• " if p.ok else "✖ ") + f"{ui.esc(p.name)}"
                         + ("" if p.ok else f": {ui.esc('; '.join(p.blockers)[:150])}"))
        if skipped:
            lines.append(ui.esc(tr(lang, "update_all_skipped", names=", ".join(skipped))))
        if token is None:
            lines.append(ui.esc(tr(lang, "no_updates")))
            await show(cq, "\n".join(lines), ui.kb([ui.back(lang, "update")]))
        else:
            conf = await svc.confirmations.peek(token)
            lines.append(ui.esc(tr(lang, "expires_in", seconds=_expiry_seconds(conf, svc))))
            await show(cq, "\n".join(lines), ui.confirm_keyboard(lang, token))
    else:
        await bad(cq, lang)


# ---------------------------------------------------------------------------------------------------- users / settings
@on_callback(F.data.startswith("x:"))
async def on_users(cq: CallbackQuery, actor: Actor, lang: str, svc: Services) -> None:
    parts = (cq.data or "").split(":")
    kind = parts[1] if len(parts) > 1 else ""
    uid = _int(parts[2], 1) if len(parts) > 2 else None
    if uid is None or kind not in ("i", "a", "r", "blk", "unb"):
        await bad(cq, lang)
        return
    if kind == "i":
        if len(parts) != 3:
            await bad(cq, lang)
            return
        require(actor, Permission.USER_VIEW)
        row = await svc.users.get(uid)
        if row is None:
            raise NotFound("user not found")
        text, markup = ui.user_detail_view(lang, dict(row), actor)
        await show(cq, text, markup)
        return
    # Mutations: plan + confirmation, bound to the state shown.
    require(actor, Permission.USER_MANAGE)
    row = await svc.users.get(uid)
    if row is None:
        raise NotFound("user not found")
    action = {"a": "approve", "r": "role", "blk": "block", "unb": "unblock"}[kind]
    role = ""
    if action == "role":
        if len(parts) != 4 or parts[3] not in (r.value for r in Role):
            await bad(cq, lang)
            return
        role = parts[3]
    elif len(parts) != 3:
        await bad(cq, lang)
        return
    if action == "approve" and row["status"] != "pending":
        text, markup = ui.user_detail_view(lang, dict(row), actor)
        await show(cq, ui.esc(tr(lang, "stale_state")) + "\n" + text, markup)
        return
    if action == "unblock" and row["status"] != "blocked":
        text, markup = ui.user_detail_view(lang, dict(row), actor)
        await show(cq, ui.esc(tr(lang, "stale_state")) + "\n" + text, markup)
        return
    if action == "block" and row["status"] == "blocked":
        text, markup = ui.user_detail_view(lang, dict(row), actor)
        await show(cq, ui.esc(tr(lang, "stale_state")) + "\n" + text, markup)
        return
    params: dict[str, Any] = {"uid": uid, "action": action, "role": role,
                              "from_status": str(row["status"]), "from_role": str(row["role"])}
    token = await svc.confirmations.create(actor, OP_USER, str(uid), plan_hash(params), params=params)
    conf = await svc.confirmations.peek(token)
    label_key = {"approve": "user_action_approve", "block": "user_action_block",
                 "unblock": "user_action_unblock"}.get(action)
    label = tr(lang, "user_action_role", role=role) if action == "role" else tr(lang, label_key or "user_action_block")
    who = row["username"] or row["display_name"] or str(uid)
    text = ui.esc(tr(lang, "confirm_user_action", action=label, target=f"{who} ({uid})")) + "\n" + ui.esc(
        tr(lang, "expires_in", seconds=_expiry_seconds(conf, svc)))
    await show(cq, text, ui.confirm_keyboard(lang, token))


@on_callback(F.data.startswith("s:"))
async def on_settings(cq: CallbackQuery, actor: Actor, lang: str, svc: Services) -> None:
    parts = (cq.data or "").split(":")
    if len(parts) != 3:
        await bad(cq, lang)
        return
    if parts[1] == "l" and parts[2] in ("en", "ar"):
        await svc.users.set_language(actor.user_id, parts[2])
        lang = parts[2]
    elif parts[1] == "n" and parts[2] in ("0", "1"):
        await svc.users.set_setting(actor.user_id, "notify", "on" if parts[2] == "1" else "off")
    else:
        await bad(cq, lang)
        return
    notify_on = await svc.users.get_setting(actor.user_id, "notify", "on") != "off"
    text, markup = ui.settings_view(lang, notify_on)
    await show(cq, text, markup)


@on_callback()
async def unknown_callback(cq: CallbackQuery, lang: str) -> None:
    await answer_cq(cq, tr(lang, "expired"), alert=True)


# ---------------------------------------------------------------------------------------------------- errors
@on_errors()
async def on_error(event: ErrorEvent, **data: Any) -> bool:
    exc = event.exception
    lang = str(data.get("lang") or "en")
    if lang not in ("en", "ar"):
        lang = "en"
    ref = secrets.token_hex(3)
    if isinstance(exc, DockerUnavailable):
        text = tr(lang, "docker_unavailable")
    elif isinstance(exc, PermissionDenied):
        text = tr(lang, "denied")
    elif isinstance(exc, Busy):
        text = tr(lang, "busy")
    elif isinstance(exc, SAFE_ERRORS):
        text = redact(str(exc))
    else:
        ev(log, "bot.unhandled", logging.ERROR, ref=ref, error=safe_exc(exc), kind=type(exc).__name__)
        text = tr(lang, "internal", ref=ref)
    upd = event.update
    try:
        if upd.callback_query is not None:
            cq = upd.callback_query
            if not getattr(cq, "_gnode_answered", False):
                await answer_cq(cq, text[:190], alert=True)
            elif isinstance(cq.message, Message):
                # Already answered once: Telegram would reject a second answer, so edit/send.
                await show(cq, ui.esc(text), None)
            elif cq.message is not None and getattr(cq.message, "chat", None) is not None and cq.bot is not None:
                await cq.bot.send_message(cq.message.chat.id, ui.esc(text))
        elif upd.message is not None:
            await upd.message.answer(ui.clip(ui.esc(text)))
    except TelegramAPIError as e:
        ev(log, "bot.error_reply_failed", logging.WARNING, error=safe_exc(e))
    return True
