#!/usr/bin/env python3
"""Gnode Update Tracker: entry point."""
import asyncio
import logging
import os
import time
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

import logutil
from config import load_config, load_env, load_inventory
from database import DB
from docker_manager import Docker, DockerError, UpdateEngine
from github import GitHubClient
from notifier import Notifier
from registry import RegistryClient
from telegram_ui import Ctx, build_router
from version_checker import Checker

log = logging.getLogger("tracker")


async def heartbeat(path):
    while True:
        try:
            Path(path).touch()
        except OSError:
            pass
        await asyncio.sleep(30)


async def scan_loop(ctx):
    sc = ctx.cfg["scan"]
    interval = sc["interval_minutes"] * 60
    await asyncio.sleep(sc["startup_delay_seconds"])
    last = ctx.db.get_setting("last_scan_ts")
    wait = max(0.0, interval - (time.time() - float(last))) if last else 0.0
    while True:
        await asyncio.sleep(wait)
        wait = interval
        if ctx.engine.busy:
            wait = 60
            continue
        try:
            await ctx.run_scan("scheduled")
        except DockerError as e:
            logutil.ev(log, "scan.docker_error", logging.ERROR, error=str(e))
        except Exception:  # noqa: BLE001
            log.exception("scheduled scan failed")


async def main():
    load_env()
    logutil.setup(os.environ.get("LOG_LEVEL", "INFO"))
    cfg = load_config()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set (put it in .env)")
    if not cfg["allowed_user_ids"]:
        raise SystemExit("config.json: allowed_user_ids is empty; add your Telegram user ID (ask @userinfobot)")
    inv = load_inventory(cfg["inventory_path"])
    db = DB(cfg["database_path"])
    db.mark_stale_ops()
    hub = None
    if os.environ.get(cfg["registry"]["dockerhub_username_env"]) and os.environ.get(cfg["registry"]["dockerhub_token_env"]):
        hub = (os.environ[cfg["registry"]["dockerhub_username_env"]], os.environ[cfg["registry"]["dockerhub_token_env"]])
    session = aiohttp.ClientSession()
    docker = Docker()
    gh = GitHubClient(session, db, cfg["github"], os.environ.get(cfg["github"]["token_env"]) or None)
    reg = RegistryClient(session, cfg["registry"]["timeout_seconds"], cfg["registry"]["max_tag_pages"], hub)
    checker = Checker(cfg, inv, db, docker, gh, reg)
    engine = UpdateEngine(cfg, inv, db, docker, checker)
    bot = Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    notifier = Notifier(bot, cfg, db, checker)
    ctx = Ctx(cfg, inv, db, checker, engine, notifier)
    ctx.bot = bot
    dp = Dispatcher()
    dp.include_router(build_router(ctx))
    await bot.set_my_commands([BotCommand(command="start", description="Dashboard"),
                               BotCommand(command="scan", description="Scan now"),
                               BotCommand(command="status", description="Bot status"),
                               BotCommand(command="validate", description="Validate inventory"),
                               BotCommand(command="help", description="Help")])
    tasks = [asyncio.create_task(scan_loop(ctx)), asyncio.create_task(heartbeat(cfg["heartbeat_path"]))]
    logutil.ev(log, "bot.start", dry_run=cfg["dry_run"], services=len(inv), allowed_users=len(cfg["allowed_user_ids"]))
    try:
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        for t in tasks:
            t.cancel()
        await session.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
