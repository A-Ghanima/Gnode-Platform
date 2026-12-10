"""Entry point.

    python -m app.main            run the bot
    python -m app.main --check    validate configuration, migrations (on a copy of the database),
                                  targets/inventory and required backup destinations, then exit.
                                  Never contacts Telegram, never polls, never writes to the production
                                  database. Exits non-zero if backups/updates would be silently disabled.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from collections.abc import Sequence
from pathlib import Path

from app.bootstrap import build_runtime, heartbeat_loop, power_loop, recover
from app.bot.app import build_bot, build_dispatcher
from app.core.config import load_dotenv, load_settings
from app.core.exceptions import ConfigError, GnodeError
from app.core.redaction import ev, safe_exc, setup_logging

log = logging.getLogger("main")


def _version() -> str:
    try:
        import app
        return str(getattr(app, "__version__", "unknown"))
    except Exception:                                    # pragma: no cover - packaging may not define it yet
        return "unknown"


async def run(check_only: bool = False) -> int:
    env = dict(os.environ)
    load_dotenv(Path(env.get("ENV_FILE", ".env")), env)
    try:
        settings = load_settings(env)
    except ConfigError as e:
        print(f"configuration error: {e}", file=sys.stderr)       # no logger yet; the message never contains secret values
        return 2
    setup_logging(settings.log_level, settings.log_dir)
    ev(log, "startup.config", logging.INFO, version=_version(),
       **{k: str(v) for k, v in settings.public_summary().items()})
    try:
        rt = await build_runtime(settings, check_only=check_only)
    except GnodeError as e:
        print(f"startup error: {e}", file=sys.stderr)
        ev(log, "startup.failed", logging.CRITICAL, error=safe_exc(e))
        return 1
    for w in rt.warnings:
        ev(log, "startup.warning", logging.WARNING, detail=w)
    for err in rt.errors:
        ev(log, "startup.error", logging.ERROR, detail=err)
    if check_only:
        try:
            if rt.errors:
                for err in rt.errors:
                    print(f"check error: {err}", file=sys.stderr)
                print(f"check FAILED ({len(rt.errors)} error(s), {len(rt.warnings)} warning(s), see log)", file=sys.stderr)
                return 1
            print("check ok" + (f" ({len(rt.warnings)} warning(s), see log)" if rt.warnings else "")
                  + " (validated on a copy; production database untouched)")
            return 0
        finally:
            await rt.close()
    if rt.errors:
        ev(log, "startup.degraded", logging.ERROR,
           detail=f"{len(rt.errors)} configuration error(s); affected features are disabled, see startup.error lines")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    svc = rt.services
    bot = build_bot(settings.telegram_token)
    dp = build_dispatcher(svc)
    try:
        await recover(rt)          # takes the single-instance lock; a duplicate instance fails here
    except GnodeError as e:
        print(f"startup error: {e}", file=sys.stderr)
        await bot.session.close()
        await rt.close()
        return 1
    tasks = [asyncio.create_task(svc.notifications.run(stop), name="notifications"),
             asyncio.create_task(rt.scheduler.run(stop), name="scheduler"),
             asyncio.create_task(heartbeat_loop(settings.heartbeat_path, stop), name="heartbeat"),
             asyncio.create_task(power_loop(svc.monitor, stop), name="power")]
    await svc.notifications.emit("system", "startup", "info", "Gnode Operations started",
                                 f"version: {_version()}, mode: {'DRY-RUN' if settings.dry_run else 'LIVE'}, "
                                 f"updates: {'on' if svc.updates else 'off'}"
                                 + (f", {len(rt.errors)} config error(s) — features disabled" if rt.errors else ""))

    async def stopper() -> None:
        await stop.wait()
        await dp.stop_polling()

    stopper_task = asyncio.create_task(stopper(), name="stopper")
    try:
        # Drop updates queued while the bot was down: a tap from before a restart must not replay
        # a state-changing action against current state.
        try:
            await bot.delete_webhook(drop_pending_updates=True)
        except Exception as e:                           # polling still works if this fails; log and continue
            ev(log, "main.drop_pending_failed", logging.WARNING, error=safe_exc(e))
        await dp.start_polling(bot, handle_signals=False, allowed_updates=["message", "callback_query"])
    except Exception as e:
        ev(log, "main.polling_error", logging.CRITICAL, error=safe_exc(e))
        return 1
    finally:
        stop.set()
        stopper_task.cancel()
        await asyncio.gather(*tasks, stopper_task, return_exceptions=True)
        await bot.session.close()
        await rt.close()
        ev(log, "main.stopped")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gnode-ops")
    ap.add_argument("--check", action="store_true",
                    help="validate configuration (on a database copy) and exit; non-zero if a feature would be disabled")
    args = ap.parse_args(argv)
    return asyncio.run(run(args.check))


if __name__ == "__main__":
    raise SystemExit(main())
