"""Import the legacy bots' data into Gnode Operations. DRY RUN unless --apply is given.

    python -m app.migrate_cli --tracker-db tracker.db --dashboard-state state.json --dashboard-audit audit.log
    python -m app.migrate_cli ... --apply

Stop the legacy bots first only if you want a perfectly static snapshot; the sources are opened read-only either way.
A dry run NEVER writes to the production database: it runs against a throw-away copy (including any
pending migrations, which are applied to the copy only). --apply takes the single-instance lock, so it
refuses to run while the bot is up.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from app.bootstrap import acquire_instance_lock
from app.core.config import load_dotenv, load_settings
from app.core.exceptions import ConfigError, GnodeError
from app.infrastructure.database.db import Database
from app.services.migration import LegacyImporter, LegacyPaths


async def run(args: argparse.Namespace) -> int:
    env = dict(os.environ)
    load_dotenv(Path(env.get("ENV_FILE", ".env")), env)
    settings = load_settings(env)
    paths = LegacyPaths(args.tracker_db, args.dashboard_state, args.dashboard_audit)
    if not any((paths.tracker_db, paths.dashboard_state, paths.dashboard_audit)):
        print("nothing to import: give at least one source file", file=sys.stderr)
        return 2
    lock_fd: int | None = None
    with tempfile.TemporaryDirectory(prefix="gnode-migrate-") as tmp:
        if args.apply:
            lock_fd = acquire_instance_lock(settings.data_dir)   # refuse while the bot is running
            db_path = settings.db_path
        else:
            db_path = Path(tmp) / "scratch.db"
            if settings.db_path.exists():
                for suffix in ("", "-wal", "-shm"):
                    src = Path(str(settings.db_path) + suffix)
                    if src.exists():
                        shutil.copy2(src, Path(str(db_path) + suffix))
        db = Database(db_path)
        await db.start()
        try:
            importer = LegacyImporter(db, settings.tz)
            report = await importer.run(paths, apply=args.apply, backup_root=args.backup_dir or settings.backup_root)
        finally:
            await db.close()
            if lock_fd is not None:
                os.close(lock_fd)
    print(report.render())
    if not args.apply:
        print("\nDry run only (production database untouched). Re-run with --apply to import.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tracker-db", type=Path, help="update-tracker's tracker.db")
    ap.add_argument("--dashboard-state", type=Path, help="dashboard's state.json")
    ap.add_argument("--dashboard-audit", type=Path, help="dashboard's audit.log")
    ap.add_argument("--backup-dir", type=Path, help="where to copy the sources before applying (default: BACKUP_ROOT)")
    ap.add_argument("--apply", action="store_true", help="actually import (default is a dry run)")
    args = ap.parse_args(argv)
    try:
        return asyncio.run(run(args))
    except ConfigError as e:
        print(f"configuration error: {e}", file=sys.stderr)
        return 2
    except GnodeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
