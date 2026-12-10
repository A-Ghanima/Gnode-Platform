"""Notifications with persisted de-duplication (restart-safe)."""
import logging

from logutil import ev
from telegram_ui import card_kb, card_text, esc, kb, result_text
from version_checker import RELEASE_AVAILABLE, UPDATE_AVAILABLE, version_pair

log = logging.getLogger("notifier")
FLAGS = {"enabled": "enabled", "updates": "notify_updates", "errors": "notify_errors"}


class Notifier:
    def __init__(self, bot, cfg, db, checker):
        self.bot, self.cfg, self.db, self.checker = bot, cfg, db, checker
        self.n = cfg["notifications"]
        self.cool = self.n["error_cooldown_hours"] * 3600

    def flag(self, name):
        v = self.db.get_setting(f"flag_{name}")
        return (v == "1") if v is not None else bool(self.n[FLAGS[name]])

    def toggle(self, name):
        self.db.set_setting(f"flag_{name}", "0" if self.flag(name) else "1")

    def _on(self, kind):
        return self.flag("enabled") and self.flag(kind)

    async def _send(self, text, markup=None):
        mid = None
        for uid in self.cfg["allowed_user_ids"]:
            try:
                m = await self.bot.send_message(uid, text, reply_markup=markup)
                mid = m.message_id
            except Exception as e:  # noqa: BLE001
                ev(log, "notify.send_failed", logging.WARNING, user_id=uid, error=str(e)[:150])
        return mid

    async def after_scan(self, res):
        if self._on("updates"):
            wanted = {UPDATE_AVAILABLE} | ({RELEASE_AVAILABLE} if self.n["notify_release_only"] else set())
            new = []
            for u in self.checker.units():
                if u["status"] in wanted and not u["dismissed"]:
                    key = f"upd:{u['id']}:{u['vk']}"
                    if not self.db.notif_seen(key):
                        new.append((u, key))
            if len(new) > self.n["max_individual"]:
                lines = []
                for u, _ in new:
                    rows = [r for _, r in u["items"] if r and r["status"] in wanted]
                    a, b = version_pair(rows[0]) if rows else ("?", "?")
                    lines.append(f"• {esc(u['name'])}: {esc(a)} → {esc(b)}")
                mid = await self._send(f"<b>{len(new)} updates available</b>\n\n" + "\n".join(lines)[:3500],
                                       kb([("Available Updates", "avail")]))
                for u, key in new:
                    self.db.notif_mark(key, "update", u["id"], u["vk"], mid)
            else:
                for u, key in new:
                    mid = await self._send("🔔 Update available\n\n" + card_text(u), card_kb(u))
                    self.db.notif_mark(key, "update", u["id"], u["vk"], mid)
            if new:
                ev(log, "notify.updates", count=len(new))
        if self._on("errors"):
            for src, items in (res.get("failures") or {}).items():
                key = f"fail:{src}"
                if self.db.notif_seen(key, within=self.cool):
                    continue
                label = {"github": "GitHub API", "registry": "Docker registry", "docker": "Docker", "internal": "Internal"}.get(src, src)
                body = "\n".join(f"• {esc(n)}: {esc(m[:140])}" for n, m in items[:6])
                await self._send(f"⚠ <b>{label} failure</b> during scan ({len(items)} service(s))\n\n{body}\n\nRepeats are suppressed for {self.n['error_cooldown_hours']}h.")
                self.db.notif_mark(key, "failure")

    async def docker_down(self, msg):
        key = "fail:docker-down"
        if self._on("errors") and not self.db.notif_seen(key, within=self.cool):
            await self._send(f"⚠ <b>Docker unreachable</b>\n{esc(msg[:300])}")
            self.db.notif_mark(key, "failure")

    async def update_result(self, res):
        if not self.flag("enabled"):
            return
        icon = {"success": "✅", "dry_run": "🧪", "unhealthy": "🚨", "failed": "❌"}.get(res["status"], "ℹ️")
        head = {"unhealthy": "Container unhealthy after update", "success": "Update completed",
                "failed": "Update failed", "dry_run": "Dry run finished"}.get(res["status"], f"Update {res['status']}")
        body = result_text({**res, "log": []}, full=False)
        await self._send(f"{icon} <b>{head}</b>\n\n{body}", kb([("Update History", "hist"), ("« Main menu", "main")]))
