"""Announces each new update exactly once per version key (never again for the same one, even after a restart or an import
from the legacy tracker, whose keys look like `upd:<unit>:<vk>`).

A notification row only counts as "announced" if it was actually delivered or is still in flight
(pending/sent/resolved). A `failed` row (e.g. no admins existed yet, Telegram rejected every recipient) or a `suppressed`
one must not silence the announcement for up to a year: the next scan re-emits it.
"""

from __future__ import annotations

from app.infrastructure.database.db import Database
from app.services.backup_manager.engine import EventSink
from app.services.notification_manager.service import fingerprint
from app.services.update_manager.checker import Checker

CATEGORY = "update.available"
_ANNOUNCED_STATUSES = ("pending", "sent", "resolved")


class UpdateNotifier:
    def __init__(self, db: Database, checker: Checker, events: EventSink) -> None:
        self.db, self.checker, self.events = db, checker, events

    async def already_announced(self, unit_id: str, vk: str) -> bool:
        marks = ",".join("?" * len(_ANNOUNCED_STATUSES))
        row = await self.db.fetchone(
            f"SELECT 1 AS x FROM notifications WHERE fingerprint IN (?, ?) AND status IN ({marks}) LIMIT 1",  # nosec B608
            (fingerprint(CATEGORY, f"{unit_id}:{vk}"), f"upd:{unit_id}:{vk}", *_ANNOUNCED_STATUSES))
        return row is not None

    async def announce_new(self) -> int:
        n = 0
        for v in self.checker.new_update_notices():
            if await self.already_announced(v["id"], v["vk"]):
                continue
            picks = [(it, r) for it, r in v["items"] if r and r["status"] == "UPDATE_AVAILABLE"]
            lines = [f"{it.name}: {r.get('installed_tag') or '?'} -> {r.get('target_tag') or r.get('latest_version') or '?'}" for it, r in picks]
            note = "Critical service: update it individually, with a second approver." if v["critical"] else ""
            await self.events.emit(CATEGORY, f"{v['id']}:{v['vk']}", "warning" if v["critical"] else "info",
                                   f"Update available: {v['name']}", "\n".join([*lines, note]).strip(), group="updates")
            n += 1
        return n
