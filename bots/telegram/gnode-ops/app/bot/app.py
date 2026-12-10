from __future__ import annotations

import contextlib
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand

from app.bot.auth import AuthMiddleware, UserRateLimit
from app.bot.context import Services
from app.bot.handlers import build_router
from app.bot.i18n import tr
from app.core.redaction import ev, safe_exc

log = logging.getLogger("bot.app")


def build_bot(token: str, session: BaseSession | None = None) -> Bot:
    return Bot(token, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))


async def setup_bot_commands(bot: Bot, lang: str = "en") -> None:
    """Register the /start /menu /help command menu (both languages). Best effort."""
    for code in ("en", "ar"):
        commands = [BotCommand(command="start", description=tr(code, "cmd_start")),
                    BotCommand(command="menu", description=tr(code, "cmd_menu")),
                    BotCommand(command="help", description=tr(code, "cmd_help"))]
        with contextlib.suppress(TelegramAPIError):
            try:
                await bot.set_my_commands(commands, language_code=code)
            except TelegramAPIError as e:
                ev(log, "bot.set_commands_failed", logging.WARNING, error=safe_exc(e))
                raise
    _ = lang


def build_dispatcher(svc: Services, limiter: UserRateLimit | None = None) -> Dispatcher:
    dp = Dispatcher()
    dp.update.outer_middleware(AuthMiddleware(svc, limiter))
    dp.include_router(build_router())

    async def _on_startup(bot: Bot) -> None:
        await setup_bot_commands(bot, svc.settings.language)

    dp.startup.register(_on_startup)
    return dp
