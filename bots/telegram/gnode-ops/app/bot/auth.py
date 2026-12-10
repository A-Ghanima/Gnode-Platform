"""Authentication middleware: identifies the Telegram user and attaches an Actor. It never grants anything itself;
permissions are enforced in the services.

- the per-user rate limit runs *before* any database work, for unknown and blocked users too
- groups/channels are ignored unless explicitly allowed (allow_groups + allowed_group_ids);
  group replies therefore only happen in explicitly allowed groups (see docs/SECURITY.md)
- unknown users are recorded as *pending* (bounded) and get one neutral message; when the
  pending table is full they are told so honestly, and new requests notify super admins
- blocked/pending users never reach a handler
- all bookkeeping dicts are bounded (no unbounded growth per distinct stranger)
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections import OrderedDict, defaultdict, deque
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message, TelegramObject, User

from app.bot import ui
from app.bot.context import Services
from app.bot.i18n import tr
from app.core.permissions import Role
from app.core.redaction import ev, safe_exc

log = logging.getLogger("bot.auth")
_MAX_TRACKED = 1000


class UserRateLimit:
    def __init__(self, max_events: int = 20, window: float = 10.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.max, self.window, self.clock = max_events, window, clock
        self._hits: dict[int, deque[float]] = defaultdict(deque)

    def allow(self, user_id: int) -> bool:
        now = self.clock()
        q = self._hits[user_id]
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.max:
            return False
        q.append(now)
        if len(self._hits) > 5000:                       # bound memory against many distinct senders
            for uid in [u for u, d in list(self._hits.items()) if not d or now - d[-1] > self.window]:
                del self._hits[uid]
            while len(self._hits) > 5000:                # still too many live senders: drop oldest
                self._hits.pop(next(iter(self._hits)))
        return True


def _bounded_put(d: OrderedDict[int, float], key: int, value: float) -> None:
    d[key] = value
    d.move_to_end(key)
    while len(d) > _MAX_TRACKED:
        d.popitem(last=False)


class AuthMiddleware(BaseMiddleware):
    def __init__(self, svc: Services, limiter: UserRateLimit | None = None) -> None:
        self.svc = svc
        self.limiter = limiter or UserRateLimit()
        self._told: OrderedDict[int, float] = OrderedDict()     # last reject/slow-down reply per user (bounded)
        self._group_logged: OrderedDict[int, float] = OrderedDict()

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]], event: TelegramObject,
                       data: dict[str, Any]) -> Any:
        user: User | None = data.get("event_from_user")
        msg = event.message if hasattr(event, "message") and getattr(event, "message", None) else None
        cbq: CallbackQuery | None = getattr(event, "callback_query", None)
        chat = (cbq.message.chat if cbq and cbq.message else None) or (msg.chat if msg else None)
        if user is None or user.is_bot or chat is None:
            return None
        s = self.svc.settings
        if chat.type != "private":
            if not (s.allow_groups and chat.id in s.allowed_group_ids):
                now = time.monotonic()
                if now - self._group_logged.get(chat.id, -1e9) > 60:
                    _bounded_put(self._group_logged, chat.id, now)
                    ev(log, "auth.group_ignored", logging.INFO, chat_id=chat.id)
                return None
        # Rate limit first: no DB work for floods, whoever they are from.
        if not self.limiter.allow(user.id):
            now = time.monotonic()
            if now - self._told.get(user.id, -1e9) > 60:   # one slow_down reply per minute, not per message
                _bounded_put(self._told, user.id, now)
                await self._answer(event, tr(s.language, "slow_down"))
            return None
        actor = await self.svc.users.resolve(user.id, user.username or "", user.full_name)
        lang = await self.svc.users.language_of(user.id, s.language)
        if actor is None:
            await self._reject(user, lang, event, data.get("bot"))
            return None
        data["actor"] = actor
        data["lang"] = lang
        data["svc"] = self.svc
        return await handler(event, data)

    async def _reject(self, user: User, lang: str, event: TelegramObject, bot: Any) -> None:
        row = await self.svc.users.get(user.id)
        now = time.monotonic()
        if row is None:
            result = await self.svc.users.register_pending(user.id, user.username or "", user.full_name)
            ev(log, "auth.unknown_user", logging.INFO, user_id=user.id, result=result)
            if result == "full":
                text = tr(lang, "pending_full")          # honest: nothing was recorded
            else:
                text = tr(lang, "pending")
                if result == "new":
                    await self._notify_admins(bot, user)
        else:
            text = tr(lang, "pending" if row["status"] == "pending" else "blocked")
        if now - self._told.get(user.id, -1e9) > 60:      # do not let a blocked user turn the bot into a message cannon
            _bounded_put(self._told, user.id, now)
            status = "unknown" if row is None else str(row["status"])
            await self.svc.audit.record(user.id, "auth.rejected", str(user.id), result="blocked", details={"status": status})
            await self._answer(event, text)

    async def _notify_admins(self, bot: Any, user: User) -> None:
        if not isinstance(bot, Bot):
            return
        rows = await self.svc.db.fetchall(
            "SELECT telegram_id FROM users WHERE status='active' AND role=? ORDER BY telegram_id",
            (Role.SUPER_ADMIN.value,))
        who = user.username or user.full_name or str(user.id)
        for r in rows:
            uid = int(r["telegram_id"])
            lang = await self.svc.users.language_of(uid, self.svc.settings.language)
            with contextlib.suppress(TelegramAPIError):
                try:
                    await bot.send_message(uid, ui.esc(tr(lang, "access_request", who=who, uid=user.id)))
                except TelegramAPIError as e:
                    ev(log, "auth.access_notify_failed", logging.WARNING, approver=uid, error=safe_exc(e))
                    raise

    @staticmethod
    async def _answer(event: TelegramObject, text: str) -> None:
        cbq = getattr(event, "callback_query", None)
        msg = getattr(event, "message", None)
        with contextlib.suppress(TelegramAPIError):
            if cbq is not None:
                await cbq.answer(text[:190], show_alert=True)
            elif isinstance(msg, Message):
                await msg.answer(text)
